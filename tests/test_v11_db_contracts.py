"""Tests for Stage 4A (PR 1): ORM & Database Table Contracts (`db_table`).

Covers SQLAlchemy/Alembic extraction, Prisma ``schema.prisma`` discovery and
dispatch, Drizzle extraction, cross-file ``db_contract`` resolution, graph
topology, hidden contracts, risk scoring, blind spots, containment, CRLF/BOM,
and cache round-trip at ``_CACHE_VERSION == 10``.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from blastradius.cache import _CACHE_VERSION, deserialize_file_facts, serialize_file_facts
from blastradius.server import (
    _graph_cache,
    ensure_graph_state,
    run_get_blast_radius,
    run_get_hidden_contracts,
)


def _write(repo: Path, rel: str, content: str, newline: str = "\n") -> None:
    target = repo / rel
    target.parent.mkdir(parents=True, exist_ok=True)
    # Always write bytes so newline translation cannot corrupt line numbers on Windows.
    data = content.replace("\n", newline) if newline != "\n" else content
    target.write_bytes(data.encode("utf-8"))


def _fresh(repo: Path) -> None:
    _graph_cache.clear()
    (repo / ".blastradius").mkdir(parents=True, exist_ok=True)


def _contract_kinds(repo: Path) -> set[tuple[str, str]]:
    res = run_get_hidden_contracts(repo_path=str(repo))
    assert "error" not in res, res
    return {(c["kind"], c["name"]) for c in res["contracts"]}


# ---------------------------------------------------------------------------
# SQLAlchemy 2.0 + classic Column + cross-file query callers
# ---------------------------------------------------------------------------


def test_sqlalchemy_models_and_query_callers_via_db_contract(tmp_path: Path) -> None:
    repo = tmp_path / "sa_repo"
    repo.mkdir()
    _write(repo, "pyproject.toml", "[project]\nname='sa'\n")
    _write(
        repo,
        "app/models.py",
        "from sqlalchemy import Integer, String\n"
        "from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column\n\n"
        "class Base(DeclarativeBase):\n"
        "    pass\n\n"
        "class User(Base):\n"
        "    __tablename__ = \"users\"\n"
        "    id: Mapped[int] = mapped_column(primary_key=True)\n"
        "    email: Mapped[str] = mapped_column()\n",
    )
    _write(
        repo,
        "app/queries.py",
        "from app.models import User\n"
        "from sqlalchemy.orm import Session\n\n"
        "def get_users(session: Session):\n"
        "    return session.query(User).all()\n\n"
        "def update_user_email(session: Session, user_id: int, email: str):\n"
        "    return session.query(User).filter(User.email == email).first()\n",
    )
    _fresh(repo)
    graph, _, _ = ensure_graph_state(repo)
    # User class definition node exists.
    user_defs = graph.find_definitions("app.models.User")
    assert len(user_defs) == 1
    user_line = user_defs[0].line_start

    blast = run_get_blast_radius(
        "app/models.py", user_line, repo_path=str(repo), change_type="signature"
    )
    assert "error" not in blast, blast
    aff_files = {a["file"] for a in blast["affected"]}
    assert "app/queries.py" in aff_files, blast
    aff_funcs = {a["function"] for a in blast["affected"] if a["file"] == "app/queries.py"}
    assert "get_users" in aff_funcs and "update_user_email" in aff_funcs, blast

    # Hidden contract: shared "users" table across models.py + queries.py.
    kinds = _contract_kinds(repo)
    assert ("db_table", "users") in kinds, kinds
    db_contract = next(
        c for c in run_get_hidden_contracts(repo_path=str(repo))["contracts"]
        if c["kind"] == "db_table" and c["name"] == "users"
    )
    roles = {s["role"] for s in db_contract["sites"]}
    assert "def:sqlalchemy" in roles and "ref:query" in roles, roles


# ---------------------------------------------------------------------------
# Alembic migrations link models and downstream queries
# ---------------------------------------------------------------------------


def test_alembic_migration_links_model_and_queries(tmp_path: Path) -> None:
    repo = tmp_path / "alembic_repo"
    repo.mkdir()
    _write(repo, "pyproject.toml", "[project]\nname='alembic'\n")
    _write(
        repo,
        "app/models.py",
        "from sqlalchemy import Integer, String\n"
        "from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column\n\n"
        "class Base(DeclarativeBase):\n"
        "    pass\n\n"
        "class User(Base):\n"
        "    __tablename__ = \"users\"\n"
        "    id: Mapped[int] = mapped_column(primary_key=True)\n"
        "    email: Mapped[str] = mapped_column()\n",
    )
    _write(
        repo,
        "app/queries.py",
        "from app.models import User\n"
        "from sqlalchemy.orm import Session\n\n"
        "def list_users(session: Session):\n"
        "    return session.query(User).all()\n",
    )
    _write(
        repo,
        "app/migrations/001_init.py",
        "from alembic import op\n"
        "import sqlalchemy as sa\n\n"
        "def upgrade():\n"
        "    op.add_column(\"users\", sa.Column(\"email\", sa.String()))\n"
        "    op.create_table(\"orders\", sa.Column(\"id\", sa.Integer(), primary_key=True))\n\n"
        "def downgrade():\n"
        "    op.drop_column(\"users\", \"email\")\n"
        "    op.drop_table(\"orders\")\n",
    )
    _fresh(repo)
    blast = run_get_blast_radius(
        "app/migrations/001_init.py", 5, repo_path=str(repo), change_type="signature"
    )
    assert "error" not in blast, blast
    aff_files = {a["file"] for a in blast["affected"]}
    assert "app/models.py" in aff_files, blast
    assert "app/queries.py" in aff_files, blast

    kinds = _contract_kinds(repo)
    assert ("db_table", "users") in kinds
    # "orders" only appears inside the migration itself, so it does not yet
    # form a multi-file db_table contract.
    assert ("db_table", "orders") not in kinds


# ---------------------------------------------------------------------------
# Prisma schema.prisma: @@map, definitions, TS + Python cross-link
# ---------------------------------------------------------------------------


def test_prisma_schema_definitions_and_cross_language_link(tmp_path: Path) -> None:
    repo = tmp_path / "prisma_repo"
    repo.mkdir()
    _write(repo, "pyproject.toml", "[project]\nname='prisma'\n")
    _write(
        repo,
        "prisma/schema.prisma",
        "model User {\n"
        "  id    Int    @id @default(autoincrement())\n"
        "  email String @unique\n"
        "  @@map(\"users\")\n"
        "}\n",
    )
    _write(
        repo,
        "app/actions.ts",
        "import { prisma } from \"./db\"\n\n"
        "export async function createOrder() {\n"
        "  return prisma.user.findMany()\n"
        "}\n",
    )
    _write(
        repo,
        "app/queries.py",
        "from app.models import User\n"
        "from sqlalchemy.orm import Session\n\n"
        "def list_users(session: Session):\n"
        "    return session.query(User).all()\n",
    )
    # SQLAlchemy model targeting the same canonical "users" table.
    _write(
        repo,
        "app/models.py",
        "from sqlalchemy import Integer, String\n"
        "from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column\n\n"
        "class Base(DeclarativeBase):\n"
        "    pass\n\n"
        "class User(Base):\n"
        "    __tablename__ = \"users\"\n"
        "    id: Mapped[int] = mapped_column(primary_key=True)\n"
        "    email: Mapped[str] = mapped_column()\n",
    )
    _fresh(repo)
    graph, _, _ = ensure_graph_state(repo)

    # find_definitions_at_lines relies on Definition(line_start/line_end) spans.
    user_defs = graph.find_definitions("prisma.schema.User")
    assert len(user_defs) == 1
    assert user_defs[0].kind == "db_model"
    assert user_defs[0].line_start <= 4 <= user_defs[0].line_end

    # Editing the prisma model reaches the TS server action AND the Python query.
    blast = run_get_blast_radius(
        "prisma/schema.prisma", 2, repo_path=str(repo), change_type="signature"
    )
    assert "error" not in blast, blast
    aff_files = {a["file"] for a in blast["affected"]}
    assert "app/actions.ts" in aff_files, blast
    assert "app/queries.py" in aff_files, blast

    kinds = _contract_kinds(repo)
    assert ("db_table", "users") in kinds, kinds
    db_contract = next(
        c for c in run_get_hidden_contracts(repo_path=str(repo))["contracts"]
        if c["kind"] == "db_table" and c["name"] == "users"
    )
    roles = {s["role"] for s in db_contract["sites"]}
    files = {s["file"] for s in db_contract["sites"]}
    assert "def:prisma" in roles
    assert "ref:query" in roles
    assert "prisma/schema.prisma" in files
    assert "app/actions.ts" in files


# ---------------------------------------------------------------------------
# Drizzle pgTable linked across files
# ---------------------------------------------------------------------------


def test_drizzle_pg_table_linked_across_files(tmp_path: Path) -> None:
    repo = tmp_path / "drizzle_repo"
    repo.mkdir()
    _write(repo, "pyproject.toml", "[project]\nname='drizzle'\n")
    _write(
        repo,
        "db/schema.ts",
        "import { pgTable, serial, integer } from \"drizzle-orm/pg-core\"\n\n"
        "export const orders = pgTable(\"orders\", {\n"
        "  id: serial(\"id\").primaryKey(),\n"
        "  total: integer(\"total\"),\n"
        "})\n",
    )
    _write(
        repo,
        "app/orders.ts",
        "import { db } from \"./db\"\n"
        "import { orders } from \"../db/schema\"\n"
        "import { eq } from \"drizzle-orm\"\n\n"
        "export function getOrders() {\n"
        "  return db.select().from(orders)\n"
        "}\n\n"
        "export function expensiveOrders() {\n"
        "  return db.select().from(orders).where(eq(orders.total, 100))\n"
        "}\n",
    )
    _fresh(repo)
    blast = run_get_blast_radius(
        "db/schema.ts", 4, repo_path=str(repo), change_type="signature"
    )
    assert "error" not in blast, blast
    aff_files = {a["file"] for a in blast["affected"]}
    assert "app/orders.ts" in aff_files, blast

    kinds = _contract_kinds(repo)
    assert ("db_table", "orders") in kinds, kinds


# ---------------------------------------------------------------------------
# .prisma discovery, containment, CRLF/BOM, no fake parse errors
# ---------------------------------------------------------------------------


def test_prisma_discovery_respects_skip_dirs_and_containment(tmp_path: Path) -> None:
    repo = tmp_path / "discovery_repo"
    repo.mkdir()
    _write(repo, "pyproject.toml", "[project]\nname='discovery'\n")
    _write(repo, "prisma/schema.prisma", "model User { id Int @id @@map(\"users\") }\n")
    # .prisma inside a skipped directory must not be indexed.
    skip_dir = repo / ".venv" / "prisma"
    skip_dir.mkdir(parents=True)
    (skip_dir / "schema.prisma").write_text(
        "model Bad { id Int @id }\n", encoding="utf-8"
    )
    _fresh(repo)
    graph, _, _ = ensure_graph_state(repo)
    indexed = set(graph._file_facts.keys())
    assert "prisma/schema.prisma" in indexed
    assert not any(".venv" in p for p in indexed), indexed

    # No parse_error_stale for any .prisma file.
    for facts in graph._file_facts.values():
        if facts.file.endswith(".prisma"):
            assert facts.parse_status == "ok", facts


def test_prisma_crlf_bom_parity(tmp_path: Path) -> None:
    base = tmp_path / "parity_base"
    crlf = tmp_path / "parity_crlf"
    for repo, nl in ((base, "\n"), (crlf, "\r\n")):
        repo.mkdir()
        _write(repo, "pyproject.toml", "[project]\nname='parity'\n", newline=nl)
        prisma = (
            "model User {\n"
            "  id    Int    @id @default(autoincrement())\n"
            "  email String\n"
            "  @@map(\"users\")\n"
            "}\n"
        )
        (repo / "prisma").mkdir()
        newline_bytes = b"\r\n" if nl == "\r\n" else b"\n"
        if nl == "\r\n":
            (repo / "prisma" / "schema.prisma").write_bytes(
                b"\xef\xbb\xbf" + prisma.encode("utf-8").replace(b"\n", newline_bytes)
            )
        else:
            (repo / "prisma" / "schema.prisma").write_bytes(prisma.encode("utf-8"))
        _write(
            repo,
            "app/models.py",
            "from sqlalchemy import Integer\n"
            "from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column\n\n"
            "class Base(DeclarativeBase):\n"
            "    pass\n\n"
            "class User(Base):\n"
            "    __tablename__ = \"users\"\n"
            "    id: Mapped[int] = mapped_column(primary_key=True)\n",
            newline=nl,
        )
        _write(
            repo,
            "app/raw.sql.py",
            'from sqlalchemy import text\n\n'
            "def run():\n"
            "    return session.execute(text(\"SELECT * FROM users\"))\n",
            newline=nl,
        )

    _fresh(base)
    base_contracts = json.dumps(run_get_hidden_contracts(repo_path=str(base)))
    _fresh(crlf)
    crlf_contracts = json.dumps(run_get_hidden_contracts(repo_path=str(crlf)))
    assert base_contracts == crlf_contracts


def test_symlink_prisma_outside_repo_not_indexed(tmp_path: Path) -> None:
    repo = tmp_path / "symlink_repo"
    repo.mkdir()
    _write(repo, "pyproject.toml", "[project]\nname='symlink'\n")
    _write(repo, "prisma/schema.prisma", "model User { id Int @id }\n")
    outside = tmp_path / "outside_schema.prisma"
    outside.write_text("model Escape { id Int @id }\n", encoding="utf-8")
    link = repo / "prisma" / "escape.prisma"
    link.parent.mkdir(exist_ok=True)
    try:
        link.symlink_to(outside)
    except OSError:
        pytest.skip("symlink creation not supported on this system")
    _fresh(repo)
    graph, _, _ = ensure_graph_state(repo)
    indexed = set(graph._file_facts.keys())
    assert "prisma/schema.prisma" in indexed
    assert not any("escape.prisma" in p for p in indexed), indexed


# ---------------------------------------------------------------------------
# Precision negatives
# ---------------------------------------------------------------------------


def test_editing_one_query_handler_does_not_flag_unrelated_handler(tmp_path: Path) -> None:
    repo = tmp_path / "precision_repo"
    repo.mkdir()
    _write(repo, "pyproject.toml", "[project]\nname='precision'\n")
    _write(
        repo,
        "app/models.py",
        "from sqlalchemy import Integer, String\n"
        "from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column\n\n"
        "class Base(DeclarativeBase):\n"
        "    pass\n\n"
        "class User(Base):\n"
        "    __tablename__ = \"users\"\n"
        "    id: Mapped[int] = mapped_column(primary_key=True)\n",
    )
    _write(
        repo,
        "app/handlers/a.py",
        "from app.models import User\n"
        "from sqlalchemy.orm import Session\n\n"
        "def handle_a(session: Session):\n"
        "    return session.query(User).all()\n",
    )
    _write(
        repo,
        "app/handlers/b.py",
        "from app.models import User\n"
        "from sqlalchemy.orm import Session\n\n"
        "def handle_b(session: Session):\n"
        "    return session.query(User).all()\n",
    )
    _fresh(repo)
    # Signature change on handle_a only.
    blast = run_get_blast_radius(
        "app/handlers/a.py", 5, repo_path=str(repo), change_type="signature"
    )
    assert "error" not in blast, blast
    aff_funcs = {a["function"] for a in blast["affected"] if a["file"].endswith("handlers/b.py")}
    assert "handle_b" not in aff_funcs, blast


def test_docstring_sql_keywords_do_not_create_refs(tmp_path: Path) -> None:
    repo = tmp_path / "docstring_repo"
    repo.mkdir()
    _write(repo, "pyproject.toml", "[project]\nname='docstring'\n")
    _write(
        repo,
        "app/utils.py",
        'def summarize():\n'
        '    """select item from list where status = active."""\n'
        "    return []\n",
    )
    _fresh(repo)
    graph, _, _ = ensure_graph_state(repo)
    facts = graph._file_facts["app/utils.py"]
    assert all(r.access_kind != "raw_sql" for r in facts.db_table_refs), facts.db_table_refs
    kinds = _contract_kinds(repo)
    assert ("db_table", "list") not in kinds


# ---------------------------------------------------------------------------
# Blind spots: unsafe vs safe Prisma raw SQL
# ---------------------------------------------------------------------------


def test_prisma_raw_sql_blind_spots_and_safe_link(tmp_path: Path) -> None:
    repo = tmp_path / "rawsql_repo"
    repo.mkdir()
    _write(repo, "pyproject.toml", "[project]\nname='rawsql'\n")
    _write(
        repo,
        "prisma/schema.prisma",
        "model User {\n"
        "  id    Int    @id\n"
        "  email String\n"
        "  @@map(\"users\")\n"
        "}\n",
    )
    _write(
        repo,
        "app/actions.ts",
        "import { prisma } from \"./db\"\n\n"
        "export async function unsafe() {\n"
        "  return prisma.$queryRawUnsafe`SELECT * FROM users WHERE id = ${t}`\n"
        "}\n\n"
        "export async function safe() {\n"
        "  return prisma.$queryRaw`SELECT * FROM users WHERE id = ${id}`\n"
        "}\n",
    )
    _fresh(repo)
    graph, _, _ = ensure_graph_state(repo)
    facts = graph._file_facts["app/actions.ts"]
    dynamic = [b for b in facts.blind_spots if b.kind == "dynamic_sql"]
    assert any("queryRawUnsafe" in b.snippet for b in dynamic), facts.blind_spots
    # Safe parameterized $queryRaw still links the "users" table.
    kinds = _contract_kinds(repo)
    assert ("db_table", "users") in kinds, kinds


# ---------------------------------------------------------------------------
# Cache round-trip at _CACHE_VERSION == 10
# ---------------------------------------------------------------------------


def test_cache_round_trip_and_version(tmp_path: Path) -> None:
    repo = tmp_path / "cache_repo"
    repo.mkdir()
    _write(repo, "pyproject.toml", "[project]\nname='cache'\n")
    _write(
        repo,
        "app/models.py",
        "from sqlalchemy import Integer, String\n"
        "from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column\n\n"
        "class Base(DeclarativeBase):\n"
        "    pass\n\n"
        "class User(Base):\n"
        "    __tablename__ = \"users\"\n"
        "    id: Mapped[int] = mapped_column(primary_key=True)\n"
        "    email: Mapped[str] = mapped_column()\n",
    )
    _write(
        repo,
        "app/queries.py",
        "from app.models import User\n"
        "from sqlalchemy.orm import Session\n\n"
        "def get_users(session: Session):\n"
        "    return session.query(User).all()\n",
    )
    _fresh(repo)
    graph, _, _ = ensure_graph_state(repo)

    from blastradius.cache import load_cache
    from blastradius.cache_codec import CACHE_MAGIC, decode_binary_payload

    raw_bytes = (repo / ".blastradius" / "cache.bin").read_bytes()
    cache_raw = decode_binary_payload(raw_bytes, CACHE_MAGIC, _CACHE_VERSION)
    assert cache_raw is not None
    assert _CACHE_VERSION == 12
    assert len(load_cache(repo)) >= 2

    # serialize_file_facts / deserialize_file_facts symmetry on a DB-carrying file.
    facts = graph._file_facts["app/models.py"]
    payload = serialize_file_facts(facts)
    assert "db_table_defs" in payload
    queries_payload = serialize_file_facts(graph._file_facts["app/queries.py"])
    assert "db_table_refs" in queries_payload
    roundtrip = deserialize_file_facts(payload)
    assert roundtrip.file == facts.file
    assert len(roundtrip.db_table_defs) == len(facts.db_table_defs)
    assert roundtrip.db_table_defs[0] == facts.db_table_defs[0]
    assert roundtrip.db_table_refs == facts.db_table_refs

    # Deterministic: a second index of the same repo yields byte-identical cache.
    cached_bytes = (repo / ".blastradius" / "cache.bin").read_bytes()
    _fresh(repo)
    ensure_graph_state(repo)
    cached_bytes_again = (repo / ".blastradius" / "cache.bin").read_bytes()
    assert cached_bytes == cached_bytes_again

    # Stored file keys use POSIX forward slashes on every OS.
    assert all("\\" not in key for key in cache_raw)


# ---------------------------------------------------------------------------
# Regression tests for 4A audit fixes
# ---------------------------------------------------------------------------


def test_sqlalchemy_core_table_sqlmodel_abstract_and_alembic_columns(tmp_path: Path) -> None:
    repo = tmp_path / "sa_core_repo"
    repo.mkdir()
    _write(repo, "pyproject.toml", "[project]\nname='sacore'\n")
    _write(
        repo,
        "app/core_tables.py",
        "from sqlalchemy import Column, Integer, MetaData, String, Table\n"
        "from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column\n"
        "from sqlmodel import SQLModel\n\n"
        "metadata = MetaData()\n"
        'users = Table("users", metadata, Column("id", Integer), Column("email_addr", String))\n\n'
        "class Base(DeclarativeBase):\n"
        "    __abstract__ = True\n\n"
        "class Account(SQLModel, table=True):\n"
        "    id: Mapped[int] = mapped_column(primary_key=True)\n\n"
        "class AccountRead(SQLModel):\n"
        "    id: Mapped[int]\n",
    )
    _write(
        repo,
        "app/migrations/002_rename.py",
        "from alembic import op\n"
        "import sqlalchemy as sa\n\n"
        "def upgrade():\n"
        '    op.add_column("users", sa.Column("role", sa.String()))\n'
        '    op.rename_table("old_users", "new_users")\n'
        '    op.create_index("ix_users_email", "users", ["email_addr"])\n',
    )
    _write(
        repo,
        "app/reports.py",
        "from sqlalchemy import text\n\n"
        "def read_new_users(conn):\n"
        '    return conn.execute(text("SELECT id FROM new_users"))\n',
    )
    _fresh(repo)
    graph, _, _ = ensure_graph_state(repo)
    defs = {d.table_name: d for d in graph._file_facts["app/core_tables.py"].db_table_defs}
    assert "users" in defs and "email_addr" in defs["users"].columns
    assert "account" in defs
    assert "base" not in defs and "accountread" not in defs

    mig_refs = graph._file_facts["app/migrations/002_rename.py"].db_table_refs
    assert any(r.table_name == "users" and r.column_name == "role" for r in mig_refs)
    assert any(r.table_name == "users" and r.column_name == "email_addr" for r in mig_refs)
    assert any(r.table_name == "new_users" for r in mig_refs)

    # Migration-only table "new_users" (no ORM model) still links to raw SQL consumer.
    blast = run_get_blast_radius(
        "app/migrations/002_rename.py", 5, repo_path=str(repo), change_type="signature"
    )
    assert "error" not in blast, blast
    aff_files = {a["file"] for a in blast["affected"]}
    assert "app/core_tables.py" in aff_files, blast
    assert "app/reports.py" in aff_files, blast


def test_python_dynamic_sql_sink_and_method_column_refs(tmp_path: Path) -> None:
    repo = tmp_path / "py_sink_repo"
    repo.mkdir()
    _write(repo, "pyproject.toml", "[project]\nname='pysink'\n")
    _write(
        repo,
        "app/models.py",
        "from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column\n\n"
        "class Base(DeclarativeBase):\n"
        "    pass\n\n"
        "class Item(Base):\n"
        '    __tablename__ = "items"\n'
        "    id: Mapped[int] = mapped_column(primary_key=True)\n"
        "    title: Mapped[str] = mapped_column()\n\n"
        "    def title_check(self) -> str:\n"
        "        return Item.title\n",
    )
    _write(
        repo,
        "app/raw_repo.py",
        "def bad_query(conn, tbl: str):\n"
        '    return conn.raw("SELECT * FROM " + tbl)\n',
    )
    _fresh(repo)
    graph, _, _ = ensure_graph_state(repo)
    mod_refs = graph._file_facts["app/models.py"].db_table_refs
    assert any(
        r.caller_symbol == "app.models.Item.title_check" and r.column_name == "title"
        for r in mod_refs
    ), mod_refs
    raw_spots = graph._file_facts["app/raw_repo.py"].blind_spots
    assert any(b.kind == "raw_sql_interpolation" for b in raw_spots), raw_spots


def test_ts_drizzle_no_false_positives_and_prisma_field_map(tmp_path: Path) -> None:
    repo = tmp_path / "ts_precision_repo"
    repo.mkdir()
    _write(repo, "pyproject.toml", "[project]\nname='tsprecision'\n")
    _write(
        repo,
        "prisma/schema.prisma",
        "model User {\n"
        '  userId Int @id @map("user_id") // primary id\n'
        '  @@map("users")\n'
        "}\n",
    )
    _write(
        repo,
        "app/api.ts",
        'import { PrismaClient } from "@prisma/client"; const tx = new PrismaClient();\n\n'
        "export const fetchUsers = async () => {\n"
        "  return tx.user.findMany()\n"
        "}\n\n"
        "export function helper(items: string[], cache: Set<string>, search: any, q: string) {\n"
        "  const copy = Array.from(items)\n"
        "  cache.delete(q)\n"
        "  const ok = search.query(`SELECT 1`)\n"
        "  const nonSql = search.query(`q=${q}`)\n"
        "  return { copy, ok, nonSql }\n"
        "}\n",
    )
    _fresh(repo)
    graph, _, _ = ensure_graph_state(repo)
    schema_def = graph._file_facts["prisma/schema.prisma"].db_table_defs[0]
    assert "user_id" in schema_def.columns and "userId" in schema_def.columns

    api_facts = graph._file_facts["app/api.ts"]
    # Arrow-function caller is attributed cleanly and alias tx.user.findMany links.
    assert any(
        r.table_name == "prisma:user" and r.caller_symbol == "app.api.fetchUsers"
        for r in api_facts.db_table_refs
    ), api_facts.db_table_refs
    # Static template and non-SQL interpolated template must NOT trigger dynamic_sql.
    assert not any(b.kind == "dynamic_sql" for b in api_facts.blind_spots), api_facts.blind_spots

    # Array.from / Set.delete must NEVER produce fake db_table contracts.
    contracts = _contract_kinds(repo)
    assert ("db_table", "users") in contracts
    assert all(name not in ("items", "q") for _kind, name in contracts), contracts


def test_schema_qualified_tables_match_and_isolate_cross_schema(tmp_path: Path) -> None:
    repo = tmp_path / "schema_repo"
    repo.mkdir()
    _write(repo, "pyproject.toml", "[project]\nname='schema'\n")
    _write(
        repo,
        "app/models.py",
        "from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column\n\n"
        "class Base(DeclarativeBase):\n    pass\n\n"
        "class PublicUser(Base):\n"
        '    __tablename__ = "users"\n'
        '    __table_args__ = {"schema": "public"}\n'
        "    id: Mapped[int] = mapped_column(primary_key=True)\n\n"
        "class AuditUser(Base):\n"
        '    __tablename__ = "users"\n'
        '    __table_args__ = {"schema": "audit"}\n'
        "    id: Mapped[int] = mapped_column(primary_key=True)\n",
    )
    _write(
        repo,
        "app/queries.py",
        "from sqlalchemy import text\n\n"
        "def read_public(conn):\n"
        '    return conn.execute(text("SELECT id FROM public.users")).fetchall()\n\n'
        "def read_audit(conn):\n"
        '    return conn.execute(text("SELECT id FROM audit.users")).fetchall()\n',
    )
    _fresh(repo)
    blast = run_get_blast_radius("app/models.py", 8, repo_path=str(repo), change_type="signature")
    funcs = {(a["file"], a["function"]) for a in blast["affected"]}
    assert ("app/queries.py", "read_public") in funcs, blast
    assert ("app/queries.py", "read_audit") not in funcs, blast


def test_alembic_dml_constraints_and_execute_blind_spot(tmp_path: Path) -> None:
    repo = tmp_path / "alembic_extra"
    repo.mkdir()
    _write(repo, "pyproject.toml", "[project]\nname='alembic_extra'\n")
    _write(
        repo,
        "app/models.py",
        "from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column\n\n"
        "class Base(DeclarativeBase):\n    pass\n\n"
        "class Order(Base):\n"
        '    __tablename__ = "orders"\n'
        "    id: Mapped[int] = mapped_column(primary_key=True)\n"
        "    user_id: Mapped[int] = mapped_column()\n",
    )
    _write(
        repo,
        "migrations/002_extra.py",
        "import sqlalchemy as sa\n"
        "from alembic import op\n\n"
        "def upgrade() -> None:\n"
        "    op.bulk_insert(sa.table('orders'), [{'id': 1}])\n"
        "    op.create_unique_constraint('uq_orders_user', 'orders', ['user_id'])\n"
        "    op.create_foreign_key('fk_orders_user', 'orders', 'users', ['user_id'], ['id'])\n"
        "    op.drop_constraint('old_fk', 'orders')\n"
        "    op.execute('UPDATE orders SET user_id = 1')\n"
        "    tbl = 'orders'\n"
        "    op.execute(f'DELETE FROM {tbl}')\n",
    )
    _fresh(repo)
    graph, _, _ = ensure_graph_state(repo)
    mig_facts = graph._file_facts["migrations/002_extra.py"]
    tables = {(r.table_name, r.column_name, r.access_kind) for r in mig_facts.db_table_refs}
    assert ("orders", None, "migration") in tables
    assert ("orders", "user_id", "migration") in tables
    assert ("users", "id", "migration") in tables
    assert ("orders", None, "raw_sql") in tables
    assert any(b.kind == "raw_sql_interpolation" for b in mig_facts.blind_spots), (
        mig_facts.blind_spots
    )


def test_legacy_model_query_and_prisma_singular_relation_skip(tmp_path: Path) -> None:
    repo = tmp_path / "legacy_query"
    repo.mkdir()
    _write(repo, "pyproject.toml", "[project]\nname='legacy'\n")
    _write(
        repo,
        "prisma/schema.prisma",
        "model Post {\n"
        "  id       Int  @id\n"
        "  authorId Int\n"
        "  author   User @relation(fields: [authorId], references: [id])\n"
        "}\n",
    )
    _write(
        repo,
        "app/models.py",
        "from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column\n\n"
        "class Base(DeclarativeBase):\n    pass\n\n"
        "class User(Base):\n"
        '    __tablename__ = "users"\n'
        "    id: Mapped[int] = mapped_column(primary_key=True)\n",
    )
    _write(
        repo,
        "app/service.py",
        "from app.models import User\n\n"
        "class SearchClient:\n"
        "    @staticmethod\n"
        "    def query(q: str) -> list[str]:\n"
        "        return [q]\n\n"
        "def find_active():\n"
        "    return User.query.filter_by(id=1).all()\n\n"
        "def run_search(req):\n"
        "    return SearchClient.query('users'), req.query.get('q')\n",
    )
    _fresh(repo)
    graph, _, _ = ensure_graph_state(repo)
    post_def = graph._file_facts["prisma/schema.prisma"].db_table_defs[0]
    assert "authorId" in post_def.columns
    assert "author" not in post_def.columns

    blast = run_get_blast_radius("app/models.py", 6, repo_path=str(repo), change_type="signature")
    funcs = {(a["file"], a["function"]) for a in blast["affected"]}
    assert ("app/service.py", "find_active") in funcs, blast
    assert ("app/service.py", "run_search") not in funcs, blast
