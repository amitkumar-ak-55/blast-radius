# BlastRadius `v1.1.0` (Stage 4) Master Engineering Plan & Risk Guide

> **Verified Stage 4 Release Baseline (`main` @ `c409cbb` -> `release/v1.1.1`, version `1.1.1`):**
> - **Package:** `blastradius-skill` `1.1.1` (`pyproject.toml`, `requires-python = ">=3.10"`, runtime deps `networkx>=3.0`, `mcp>=1.0`, `tree-sitter>=0.23`, `tree-sitter-typescript>=0.23`)
> - **MCP Surface (5 consolidated tools):** `get_blast_radius`, `get_symbol_context`, `verify_edit_impact`, `trace_error`, `get_architecture_view` (`schema_overhead`: `5` tools, `964` est. tokens in `benchmarks/results/fullstack_eval.json`)
> - **Quality & CI Gates:** `pytest -q`, `mypy src/blastradius` (strict `disallow_untyped_defs = true`), `ruff check src tests scripts evals benchmarks`, `python evals/run_evals.py`, `python scripts/install_check.py --stdio`
> - **Benchmark Baselines (`Windows`):** `fullstack_eval.json` (`8` tasks, `n=3`) median `confirmed_f1 = 0.9667` (`v1_f1 = 0.9667`); `git_replay_eval.json` `9` commits (`n=1`; `42bf481693` on `@dataclass FileFacts`: `v1_graph` P=`0.3846` / R=`0.7143` / F1=`0.5000` / TestR=`1.0000` vs `ast_routed` P=`1.0000` / R=`0.2857` / F1=`0.4444` / TestR=`1.0000`, `actual_change = "dataclass_schema_additive"`)
> - **Cache Schema:** `_CACHE_VERSION = 9` in `src/blastradius/cache.py`
>
> **v1.1.2 patch:** `.jsx` raw-ampersand recovery in `ts_parser.py` (`144/144` `.js`/`.jsx` files parse with `0` warnings; `135 passed`) and committed `benchmarks/results/real_projects_ab_eval.json`.
>
> **v1.2.0 release (`release/v1.2.0`):** Collision-safe symbol identity & exact call-site output, 1-command consent onboarding (`uvx blastradius-skill` / `blastradius init` / `doctor` / `uninstall`) with packaged `SKILL.md` & `references/`, Phase 0 OpenCode `2.4.5` `codemode: false` native tool exposure proof (`17` native vs. `12` wrapped tools), and `n = 2` paired weak-agent A/B validation (`codex` `gpt-5.6-luna`, `low` effort) in `benchmarks/results/real_projects_ab_eval.json` (`2 / 2` pass across all 6 arms, `0` out-of-scope lines, `2 / 2` Task 3 skip rate).

---

## 1. Stage 4 Objective & Sequential Execution Strategy

`v1.0.1` proved cross-stack precision on FastAPI routes, `Depends()` chains, Pydantic `BaseModel`, React JSX props, axios wrappers, Next.js App Router API routes, and client/server module boundaries (`0.9667` median F1). In production Python + TypeScript repositories, three high-frequency blind spots remain:

1. **Silent Database Schema Coupling (Sub-Plan 4A):** Changing a SQLAlchemy model column, Alembic migration, Prisma `schema.prisma` model, or Drizzle `pgTable`/`mysqlTable`/`sqliteTable` breaks ORM queries and raw SQL statements across the repo even though migrations, schemas, and query files rarely share Python/TS call edges.
2. **Dataclass / TypedDict / NamedTuple Hub Over-Reporting (Sub-Plan 4B):** On `git_replay_eval.json`, commit `42bf481693` (`FileFacts` in `src/blastradius/indexer.py`) added three optional defaulted fields (`env_refs`, `state_accesses`, `contract_endpoints`) and scored `recall = 0.7143` vs `precision = 0.2632`. Because `v1.0.1` only models field-level schemas on Pydantic `BaseModel` (and `blast.py` only reduces traversal `max_depth` on `additive_compatible` rather than pruning passive imports/type annotations), hub dataclasses fan out to read-only type-annotated modules.
3. **Invisible Next.js Server Action RPC Boundaries (Sub-Plan 4C):** Modern Next.js App Router applications invoke `"use server"` functions directly from `"use client"` components (`<form action={...}>`, `<button formAction={...}>`, `useActionState(...)`, `useFormState(...)`, `await action(...)`). Today `extract_nextjs_react` sets `is_server_module = True` for top-level `"use server"` modules (`src/blastradius/extractors/nextjs_react.py`), causing `resolve_nextjs_react` (`src/blastradius/extractors/nextjs_resolver.py`) to misreport legal Client Component -> Server Action imports as `BoundaryViolation`s while failing to model `"server_action"` edges cleanly.

### Branch & PR Rollout Order

Execute Stage 4 as **three strict sequential PRs** off `main` (or sequential commits merged into a Stage 4 integration branch `feat/v1.1-contracts` before merging to `main`). Never mix two sub-plans in a single PR, and keep every PR independently green across all existing tests, `mypy`, `ruff`, `install_check.py --stdio`, benchmarks, and the 6-job CI matrix (`ubuntu-latest`, `macos-latest`, `windows-latest` x Python `3.10`/`3.12`):

1. **PR 1 (`feat/v1.1-db-contracts`):** Sub-Plan 4A — ORM & Database Table Contracts (`db_table`)
2. **PR 2 (`feat/v1.1-dataclass-precision`):** Sub-Plan 4B — Dataclass, `TypedDict` & `NamedTuple` Precision Fix
3. **PR 3 (`feat/v1.1-server-actions`):** Sub-Plan 4C — Next.js App Router Server Actions (`"use server"`)

---

## 2. Global Architecture Invariants & Guardrails

Every change across 4A, 4B, and 4C must satisfy all rules below:

1. **5-Tool MCP Surface Freeze:** Do **not** add new `@mcp.tool` entrypoints or new required tool parameters in `src/blastradius/server.py`. Keep `schema_overhead.est_tokens <= 964` (`5` tools). Surface all `v1.1.0` capabilities through existing `get_blast_radius`, `get_symbol_context`, `verify_edit_impact`, `trace_error`, and `get_architecture_view`. Update `references/output-schema.md` in the same PR as any response field or `contracts[].kind` change.
2. **Zero New Runtime Dependencies:** Keep `[project.dependencies]` in `pyproject.toml` unchanged (`networkx`, `mcp`, `tree-sitter`, `tree-sitter-typescript`). Use Python stdlib only for `.prisma` parsing and SQL pattern matching.
3. **Module Line Budget (`< 400` lines per new module):** Keep every new extractor/resolver module strictly under `400` lines, and avoid adding bulk logic inside existing large core files (`indexer.py`: 1295 lines, `ts_parser.py`: 1390 lines, `resolver.py`: 1166 lines, `graph.py`: 877 lines, `blast.py`: 828 lines, `server.py`: 913 lines, `nextjs_resolver.py`: 354 lines). Delegate from parse/resolve hooks into dedicated extractor modules.
4. **Sequential Cache Version Bumps (`src/blastradius/cache.py`):**
   - PR 4A bumps `_CACHE_VERSION` from `6` to `7` (adds `db_table_defs`, `db_table_refs` to `FileFacts`).
   - PR 4B bumps `_CACHE_VERSION` from `7` to `8` (adds `structured_types`, `structured_usages` to `FileFacts`).
   - PR 4C bumps `_CACHE_VERSION` from `8` to `9` (adds `has_use_server`, `server_action_defs`, `server_action_refs` to `FileFacts`).
   - Every new `FileFacts` item must be a `@dataclass(frozen=True)` in `src/blastradius/extractors/models.py` with JSON-primitive fields (`str`, `int`, `bool`, `tuple[str, ...]`), `default_factory=list` on `FileFacts`, a paired `deserialize_*` helper in `models.py`, and full round-trip support in `cache.py:serialize_file_facts` and `cache.py:deserialize_file_facts`.
5. **No Regression on Existing F1 or Tests:** Do not weaken `breaking_change` traversal, Pydantic `BaseModel` breaking checks, or HTTP `api_contract` resolution. After each PR, verify `fullstack_eval.json` median F1 stays `>= 0.9667`.
6. **Workspace, Stdio & Determinism Hygiene:**
   - Never call `print()` to `stdout` in `src/blastradius/` (warnings go to `sys.stderr`).
   - All stored file paths must be relative POSIX paths validated via `resolve_contained_path` / `read_source_file`. No lowercase mangling of filesystem paths; respect `.gitignore`, `SKIP_DIRS`, symlink containment, `MAX_FILE_BYTES`, binary NUL checks, `utf-8-sig`, and CRLF->LF normalization.
   - Sort every list, edge, contract, and dict key deterministically; keep outputs byte-identical across Windows, macOS, and Linux.

---

## 3. Sub-Plan 4A (PR 1): ORM & Database Table Contracts (`db_table`)

**Goal:** Detect table definitions and column schemas across SQLAlchemy (`1.x`/`2.0`), Alembic, Prisma (`schema.prisma`), and Drizzle ORM, plus ORM queries and explicitly scoped raw SQL statements; wire directional `"db_contract"` dependencies into `BlastGraph` so edits to models, migrations, or schemas surface every affected query and migration, and surface shared DB tables in `contracts` (`kind="db_table"`).

### 3.1 File-by-File Plan (PR 1)

| File | Action | Purpose & Size Budget |
| :--- | :--- | :--- |
| `src/blastradius/extractors/models.py` | Edit | Add `DbTableDef`, `DbTableRef`, `deserialize_db_table_def`, `deserialize_db_table_ref` (`< 350` lines total). |
| `src/blastradius/extractors/db_sqlalchemy.py` | Create | Pure Python AST extractor for SQLAlchemy models/tables, Alembic `op.*` migrations, ORM queries, and scoped raw SQL (`< 400` lines). |
| `src/blastradius/extractors/db_ts_orm.py` | Create | Deterministic `.prisma` schema parser (`parse_prisma_schema`) + Tree-sitter Drizzle ORM / Prisma Client / TS raw SQL extractor (`< 400` lines). |
| `src/blastradius/extractors/db_resolver.py` | Create | Cross-file table/column contract linking, canonical `TABLE:<name>` normalization, and `"db_contract"` `ResolvedEdge` emission (`< 400` lines). |
| `src/blastradius/indexer.py` | Edit | Add `.prisma` file discovery and parse dispatch, `db_table_defs`/`db_table_refs` fields on `FileFacts`, and call `extract_sqlalchemy_db` inside `parse_python_source`. |
| `src/blastradius/ts_parser.py` | Edit | Call `extract_ts_db` inside `parse_ts_source` and append `db_table_defs` / `db_table_refs` (+ any `dynamic_sql` blind spots). |
| `src/blastradius/cache.py` | Edit | Bump `_CACHE_VERSION = 7`; serialize/deserialize `db_table_defs` and `db_table_refs`. |
| `src/blastradius/resolver.py` | Edit | Add `db_contracts: tuple[DbContractRecord, ...] = ()` (or normalized table records) on `ResolutionResult`; call `resolve_db_contracts(...)` inside `resolve_references`. |
| `src/blastradius/graph.py` | Edit | Add `"db_contract"` to `_TRAVERSAL_EDGE_TYPES`; suppress virtual `"db_table_slot"` nodes alongside `"jsx_prop_slot"`/`"pydantic_field_slot"`; populate `db_table` `ContractMatch`es in `get_hidden_contracts`. |
| `src/blastradius/risk.py` | Edit | Count `kind == "db_table"` inside `hidden_contracts` risk factor (`min(10, db_count * 5)` capped inside 20-pt budget) without changing output when `db_count == 0`. |
| `src/blastradius/extractors/blind_spots_ts.py` | Edit | Emit `BlindSpot(kind="dynamic_sql", severity="high")` for unsafe interpolated SQL (`$queryRawUnsafe`, `$executeRawUnsafe`, non-tagged template/concat passed to `query`/`raw`). |
| `references/output-schema.md` | Edit | Document `contracts[].kind = "db_table"` and `"db_contract"` traversal/confidence behavior. |
| `tests/test_v11_db_contracts.py` | Create | Comprehensive unit + integration + containment/CRLF/cache tests for PR 1. |

### 3.2 Exact Data Contracts (`src/blastradius/extractors/models.py`)

```python
@dataclass(frozen=True)
class DbTableDef:
    """A database table definition extracted from SQLAlchemy, Prisma, or Drizzle."""

    table_name: str
    model_symbol: str
    file: str
    columns: tuple[str, ...]
    line: int
    orm: str  # "sqlalchemy" | "alembic" | "prisma" | "drizzle"


@dataclass(frozen=True)
class DbTableRef:
    """An ORM query, migration step, or raw SQL reference touching a DB table."""

    table_name: str
    column_name: str | None
    caller_symbol: str
    file: str
    line: int
    access_kind: str  # "query" | "migration" | "raw_sql"
```

Add `deserialize_db_table_def(data: dict[str, Any]) -> DbTableDef` and `deserialize_db_table_ref(data: dict[str, Any]) -> DbTableRef` right next to existing `deserialize_*` functions in `models.py`.

### 3.3 `.prisma` Discovery & Dispatch in `src/blastradius/indexer.py` (Trapdoor Guard!)

Because `iter_python_files` calls `iter_source_files(repo_root, extensions=PYTHON_EXTENSIONS)` (`indexer.py:456`), keep `PYTHON_EXTENSIONS = (".py",)` unchanged and handle `.prisma` cleanly in all four places inside `indexer.py`:

1. Add `PRISMA_EXTENSIONS: tuple[str, ...] = (".prisma",)` next to `PYTHON_EXTENSIONS` and `TS_EXTENSIONS`. Either set `SUPPORTED_EXTENSIONS = PYTHON_EXTENSIONS + TS_EXTENSIONS + PRISMA_EXTENSIONS` OR match `.prisma` inside `_matches_extensions` when `extensions == SUPPORTED_EXTENSIONS` (preferred if any external caller treats `SUPPORTED_EXTENSIONS` as Python+TS, though checking `tests/test_indexer_and_resolver.py` confirms `.prisma` works cleanly via `_matches_extensions` in both `_iter_files_git` and `_iter_files_walk`). Wait: including `".prisma"` in `SUPPORTED_EXTENSIONS` guarantees `_iter_files_git` (`git ls-files`) AND `_iter_files_walk` (`os.walk`) both discover `.prisma` under arbitrary monorepo directories while still respecting `SKIP_DIRS`, `.gitignore`, and symlink containment.
2. Update `language_for_file(posix_file: str) -> str`: return `"prisma"` if `posix_file.endswith(PRISMA_EXTENSIONS)`.
3. Update `module_path_for_file(posix_file: str) -> str`: strip `.prisma` BEFORE `replace("/", ".")` so `prisma/schema.prisma` becomes `"prisma.schema"` instead of `"prisma.schema.prisma"`.
4. **CRITICAL:** Update `parse_file(filepath: Path, repo_root: Path) -> FileFacts` **before** calling `parse_ts_source` or `parse_python_source`:
   ```python
   if lang == "prisma":
       from blastradius.extractors.db_ts_orm import parse_prisma_schema

       return parse_prisma_schema(posix, source, lines)
   ```
   Never send `.prisma` text to `ast.parse()` or Tree-sitter TSX/TS! Routing `.prisma` after `read_source_file(...)` guarantees `.prisma` files inherit symlink containment, 1 MB cap, binary NUL checks, `utf-8-sig` decoding, and CRLF->LF normalization automatically.

### 3.4 Python Extractor Spec (`src/blastradius/extractors/db_sqlalchemy.py`)

Expose `extract_sqlalchemy_db(tree: ast.Module, file_posix: str, mod_prefix: str, lines: list[str]) -> SqlAlchemyDbExtraction` (returns `db_table_defs`, `db_table_refs`). Hook into `parse_python_source` (`indexer.py:1255`) alongside `extract_fastapi_pydantic`.

- **SQLAlchemy Model & Table Definitions (`orm="sqlalchemy"`):**
  - Identify declarative classes: base matches `Base`, `DeclarativeBase`, `DeclarativeMeta`, `SQLModel`, `db.Model`, `Model`, OR class body defines `__tablename__` / `Mapped[...]` / `mapped_column(...)` / `Column(...)`.
  - Resolve `table_name`:
    - If `__tablename__ = "users"` (`ast.Constant(str)`), normalize to `"users"`.
    - Else if `SQLModel` with `table=True` class keyword, use `node.name.lower()`.
    - Else if `__tablename__` is dynamic (`@declared_attr` / call / f-string): do **not** guess; emit `BlindSpot(kind="dynamic_db_table", severity="medium")` in `blind_spots.py` or `SqlAlchemyDbExtraction`.
  - Also detect standalone `users = Table("users", metadata, Column("id", ...), Column("email", ...))` assignments -> `DbTableDef(table_name="users", model_symbol=f"{mod_prefix}.users", ...)`.
  - Extract `columns: tuple[str, ...]`:
    - Annotated fields `email: Mapped[str] = mapped_column("email_addr", ...)` or `mapped_column(...)`: prefer explicit string literal positional/keyword `name="..."` if given, else target attribute name.
    - Classic `email = Column(...)` / `Column("email_addr", ...)`: prefer explicit first constant `str` arg (note in SQLAlchemy `Column("col_name", String)` the type can also follow, whereas `Column(String)` has a `Name`/`Call` arg0, not `Constant(str)`!).
    - Skip `_`-prefixed attributes and `relationship(...)` attributes.
- **Alembic Migrations (`access_kind="migration"`):**
  - Inspect calls to `op.<method>` (and `alembic.op.<method>`):
    - `create_table(tbl, Column("id", ...), ...)` / `drop_table(tbl)`: emit `DbTableRef(table_name=tbl, column_name=None, ..., access_kind="migration")` (and optionally emit column migration refs for `create_table` `Column(...)` args).
    - `add_column(tbl, Column(col, ...))` / `drop_column(tbl, col)` / `alter_column(tbl, col, ...)`: emit `DbTableRef(table_name=tbl, column_name=col, ..., access_kind="migration")` (also handle `new_column_name="..."` keyword on `alter_column`, and `table_name=` / `column_name=` keyword forms).
    - `rename_table(old_tbl, new_tbl)`: emit migration refs for both `old_tbl` and `new_tbl`.
    - `create_index(idx, tbl, [col1, ...])` / `drop_index(idx, table_name=tbl)`: emit refs for `tbl` and constant string columns.
- **ORM Queries (`access_kind="query"`):**
  - Remember queries live in files that *import* SQLAlchemy models (`from app.models import User`). Since `db_sqlalchemy.py` only inspects one file's AST at a time, store a resolvable symbolic prefix when table name is not locally literal: e.g. `table_name=f"sym:{model_expr}"`!
  - Patterns to extract in function scope (fallback module scope):
    - `select(Model, ...)`, `update(Model)`, `delete(Model)`, `insert(Model)` (both bare and `sa.select(...)` / `sqlalchemy.select(...)`).
    - `session.query(Model)` / `db.query(Model)` / `session.get(Model, pk)` / `db.get(Model, pk)` where `Model` starts uppercase (or resolves via `table_name=f"sym:{model_expr}"`, which `db_resolver.py` verifies strictly against known `DbTableDef` symbols — eliminating false positives on non-DB `.get()` / `.query()` calls!).
    - Class attribute accesses in query context or typed variable access: e.g. `User.email` -> `DbTableRef(table_name=f"sym:User", column_name="email", ...)` and local annotated/instantiated vars `u: User` / `u = User(...)` -> `u.email` (`sym:User`, `column_name="email"`). Filter out non-column class calls (`.metadata`, `Model(...)` class instantiation when resolving only in `db_resolver` against `DbTableDef.columns`!).
- **Scoped Raw SQL (`access_kind="raw_sql"`):**
  - **Strict Sink Requirement:** NEVER match SQL keywords in arbitrary strings (docstrings, logs, comments, error messages). Only inspect string literal arguments inside SQL execution sinks: `text`, `sa.text`, `sqlalchemy.text`, `exec_driver_sql`, `execute`, `executemany`, `executescript`, `fetch`, `fetchrow`, `fetchval`, `fetchall`, `fetchone`, `raw`.
  - When arg0 (or `statement=` kwarg) is a constant string containing DML/DDL keywords (`SELECT`, `INSERT`, `UPDATE`, `DELETE`, `ALTER TABLE`), extract referenced table identifier(s) via regex after `FROM`, `JOIN`, `INTO`, `UPDATE`, `ALTER TABLE`, `TRUNCATE TABLE`, stripping schema qualifiers (`public.users` -> `users`) and quotes (`"`, `` ` ``, `'`).
  - Dynamic f-string / `.format()` / `%` / `+` SQL in these sinks already triggers `BlindSpot(kind="dynamic_sql", severity="high")` via `extractors/blind_spots.py`; verify dynamic SQL inside `exec_driver_sql` / `text` is covered too.

### 3.5 TypeScript & Prisma Extractor Spec (`src/blastradius/extractors/db_ts_orm.py`)

1. **`parse_prisma_schema(file_posix: str, source: str, lines: list[str]) -> FileFacts`:**
   - Parse `model <ModelName> { ... }` blocks line-by-line cleanly (brace depth tracking; ignore `//` comments and `///` doc comments; ignore `enum`, `datasource`, `generator`, `type` blocks for table extraction).
   - Inside each `model <ModelName>` block:
     - Default Prisma client delegate name is `ModelName[0].lower() + ModelName[1:]` (e.g. `User` -> `user`, `OrderItem` -> `orderItem`).
     - Look for `@@map("sql_table_name")`. Set `table_name = mapped_name` if present, else `ModelName.lower()` (note: store canonical `table_name` cleanly AND emit a `Definition` node in `FileFacts`: `Definition(name=ModelName, qualified_name=f"{mod_prefix}.{ModelName}", file=file_posix, line_start=start_ln, line_end=end_ln, kind="db_model", signature=f"model {ModelName}", docstring=f"@@map({mapped_name})" if mapped_name else "")`!).
     - **Why emitting `Definition(kind="db_model")` matters:** `find_definitions_at_lines("prisma/schema.prisma", line, graph)` inside `src/blastradius/blast.py` relies on `Definition` spans `[line_start, line_end]`! Without `Definition` records in `prisma/schema.prisma`, calling `get_blast_radius("prisma/schema.prisma", 14)` falls back to the module node instead of isolating only the modified `model User` block!
     - Extract scalar column names: for each field line `colName FieldType ...` (skipping lines starting with `@` / `@@` and relation arrays `Post[]`), record `colName` (or `@map("db_col")` if mapped, or both — wait: store DB column name `"db_col"` when `@map("db_col")` is specified or include Prisma field name in resolver alias map so both TS `prisma.user.findMany({ where: { userId } })` and SQL `user_id` match cleanly!).
2. **`extract_ts_db(root, file_posix, mod_prefix, src_bytes, lines) -> TsDbExtraction`:**
   - **Drizzle (`orm="drizzle"`):**
     - Detect top-level or exported `const users = pgTable("users", { id: serial("id"), email: text("email") })` (also `mysqlTable`, `sqliteTable`, plus schema-scoped `pgSchema("auth").table("users", ...)`).
     - Extract table string arg `"users"`, `model_symbol = f"{mod_prefix}.{var_name}"`, and columns from the column object literal keys (plus explicit SQL name string arg if given).
     - Detect Drizzle queries: `db.select(...).from(users)`, `db.insert(users)`, `db.update(users)`, `db.delete(users)` -> emit `DbTableRef(table_name=f"sym:{tbl_expr}", column_name=None, ..., access_kind="query")`.
     - Detect column accesses like `eq(users.email, ...)` inside `.where(...)` / `.set({ email: ... })` -> `DbTableRef(table_name=f"sym:{tbl_expr}", column_name=col, ...)`.
   - **Prisma Client (`prisma.<delegate>.<op>(...)`):**
     - Match member calls `recv.<delegate>.<op>(args)` where `<op>` is in Prisma's model query set (`findUnique`, `findUniqueOrThrow`, `findFirst`, `findFirstOrThrow`, `findMany`, `create`, `createMany`, `createManyAndReturn`, `update`, `updateMany`, `upsert`, `delete`, `deleteMany`, `count`, `aggregate`, `groupBy`) and `<delegate>` starts lowercase.
     - Emit `DbTableRef(table_name=f"prisma:{delegate}", column_name=None, ..., access_kind="query")`. Note: `db_resolver.py` resolves `prisma:{delegate}` ONLY when a matching Prisma `DbTableDef` exists in the repo (avoiding false positives on arbitrary `foo.bar.update()` methods in repos without Prisma!).
     - Bonus static column extraction: when `args` has `{ where: { email: ... } }`, `{ select: { id: true, email: true } }`, `{ data: { email: ... } }`, or `{ orderBy: { createdAt: ... } }` with static keys, emit `column_name` refs too (`table_name=f"prisma:{delegate}"`, `column_name=key`).
   - **TS Raw SQL (`access_kind="raw_sql"`):**
     - Inspect static template strings (or string literals) inside `sql\`...\``, `*.$queryRaw\`...\``, `*.$executeRaw\`...\``, `*.query("...")`, `*.raw("...")`. Extract table names via shared SQL table extractor.
     - Keep Prisma tagged templates `prisma.$queryRaw\`SELECT * FROM users WHERE id = ${id}\`` safe from `dynamic_sql` warnings (tagged templates in Prisma/Postgres are parameterized!), while extracting `"users"` from static text fragments. Emit `BlindSpot(kind="dynamic_sql", severity="high")` in `blind_spots_ts.py` ONLY for `$queryRawUnsafe`, `$executeRawUnsafe`, or non-tagged template/string-concat SQL inside `query`/`execute`/`raw`.

### 3.6 Cross-File Resolution & Graph Topology (`db_resolver.py`, `graph.py`, `risk.py`)

**Crucial Precision Rule — Directional Producer/Consumer Topology:**
Never emit symmetric `query_A <-> query_B` edges! Editing a handler that runs `SELECT * FROM users` must **not** flag unrelated handlers running `SELECT * FROM users`. Instead, separate:

- **Schema Producers:** `DbTableDef` (`sqlalchemy`, `prisma`, `drizzle`) **and** `DbTableRef(access_kind="migration")` (`alembic` migrations).
- **Schema Consumers:** `DbTableRef(access_kind in ("query", "raw_sql", "migration"))`.

In `src/blastradius/extractors/db_resolver.py`:
1. Build a unified table registry from all `DbTableDef`s across Python + TypeScript + `.prisma`:
   - Normalize SQL table names canonically: `norm = raw.strip().strip('"\'`').lower()`.
   - Map `model_symbol -> norm_table`, `(file, bare_var_or_class) -> model_symbol -> norm_table` (via `import_map`), and Prisma delegates `delegate -> (prisma_def, norm_table)` (handling `@@map` so Prisma `prisma.user.findMany` links to `model User` **and** to SQL table `"users"`!).
2. Resolve every `DbTableRef`:
   - `sym:<expr>`: resolve `<expr>` using `resolve_symbol(expr, file)` (plus same-file `model_symbol`). Skip if it does not resolve to any registered `DbTableDef`! Set `confidence = "direct"` when resolved statically (`via-import` if re-exported).
   - `prisma:<delegate>`: resolve strictly against Prisma `DbTableDef` delegates. Confidence = `"direct"`.
   - Literal table string (`raw_sql`, `migration`): normalize `norm = normalize_table_name(ref.table_name)`. Confidence = `"direct"` when matching an explicit `DbTableDef` or exact SQL table name, or `"name-match-only"` when linked solely across raw SQL statements with no ORM/schema definition.
   - If `ref.column_name` is set and the matched `DbTableDef` has `columns`: verify/match column (or still link at table level when schema lacks column metadata).
3. **Graph Edges (`edge_type="db_contract"`):**
   - Look at `BlastGraph.get_reverse_dependencies`: BFS traverses **incoming edges (`pred -> target`)**.
   - Emit virtual table hub node IDs `table_node = f"TABLE:{norm_table}"` (and mark `kind="db_table_slot"` in `graph.py:_populate_nodes` so virtual table nodes are skipped in user-visible `AffectedInfo` output, mirroring `jsx_prop_slot` and `pydantic_field_slot`!).
   - Wire:
     - For each resolved consumer `ref` (`caller_qn`): `caller_qn --db_contract (conf)--> TABLE:{norm_table}`.
     - For each producer (`DbTableDef.model_symbol`, plus Alembic migration function symbols with `access_kind=="migration"`):
       - `TABLE:{norm_table} --db_contract_slot (transparent, "direct")--> producer_qn`.
     - Wait: add `"db_contract"` to `_TRAVERSAL_EDGE_TYPES` (`graph.py:25`) and `"db_contract_slot"` to `_TRANSPARENT_EDGE_TYPES` (`graph.py:35`)!
     - Trace both edit cases with this exact topology:
       - Edit `User` model (`models.py`), `model User` (`schema.prisma`), Drizzle `users` (`db/schema.ts`), or `alembic upgrade()` -> reverse BFS from `producer_qn` hops 0 depth across transparent `db_contract_slot` to `TABLE:{norm_table}`, then 1 depth across `db_contract` to every `query`, `raw_sql`, and `migration` site! Notice migrations also link to ORM models (`model_symbol` and queries are notified when a migration edits `users`, and editing `models.py` notifies migrations touching `users`!). Wait: to make editing an Alembic migration (`upgrade`) reach `User` model (`models.py`) too (since `models.py` isn't a consumer ref), also emit `model_symbol --db_contract ("direct")--> mig_caller_qn` when `DbTableDef` exists! Check: does `mig_caller_qn --db_contract--> TABLE:users --db_contract_slot--> model_symbol` create an unwanted query->query path? **No**, because queries only point *into* `TABLE:users`, never out of `TABLE:users`! Only producers (`DbTableDef` and migrations) have outgoing `TABLE:users --db_contract_slot--> producer` edges.
4. **Contracts Surface (`graph.py:get_hidden_contracts` & `risk.py`):**
   - Populate `self._db_tables_by_name` in `BlastGraph._populate_contracts`.
   - In `get_hidden_contracts`, emit `ContractMatch(kind="db_table", name=norm_table, confidence=conf, sites=sorted_sites)` whenever a table has `>= 2` distinct non-test files (e.g., `schema.prisma` + `actions.ts`, or `models.py` + `alembic/001.py`, or two raw SQL files).
   - Site dicts follow the existing contract shape: `{"file": ..., "line": ..., "role": ..., "symbol": ...}` with roles `"def:sqlalchemy"`, `"def:prisma"`, `"def:drizzle"`, `"ref:query"`, `"ref:migration"`, `"ref:raw_sql"`.
   - In `risk.py:assess_change_risk_result`, factor `"hidden_contracts"` adds `db_count = sum(1 for c in contracts if c.kind == "db_table")` (`min(10, db_count * 5)` capped at total `20`). Keep `contract_reason` identical to `v1.0.1` when `db_count == 0` so no existing risk string assertions change; append `", {db_count} DB table(s)"` when `db_count > 0`.

### 3.7 PR 1 Tests (`tests/test_v11_db_contracts.py`) & Exit Gate

Write `tests/test_v11_db_contracts.py` covering at minimum:
1. SQLAlchemy 2.0 `Mapped`/`mapped_column` + classic `Column` model edit -> `get_blast_radius` finds cross-file `select(User)` / `session.query(User)` / `update(User)` callers via `db_contract`.
2. Alembic `op.add_column` / `op.drop_column` / `op.alter_column` migration edit -> finds SQLAlchemy model and downstream queries (`db_contract`).
3. Prisma `schema.prisma` with `@@map("users")` -> `find_definitions_at_lines` maps line inside `model User` to `prisma.schema.User`, connects `prisma.user.findMany(...)` in TS **and** Python SQLAlchemy/raw SQL targeting `"users"` -> both `affected` (`db_contract`) and `contracts` (`kind="db_table"`).
4. `.prisma` discovery respects `SKIP_DIRS` / `.gitignore`, rejects symlink escape, normalizes CRLF + UTF-8 BOM, never emits fake Python/TS `parse_error_stale`.
5. Drizzle `pgTable("orders", ...)` -> `db.select().from(orders)` / `eq(orders.total, ...)` linked across files.
6. Precision negative tests: editing one `select(User)` query handler does **not** report unrelated `select(User)` handlers; docstrings/comments containing `"select item from list"` do **not** create `DbTableRef`; `$queryRawUnsafe(\`SELECT * FROM ${t}\`)` emits `BlindSpot(kind="dynamic_sql")` while safe parameterized `$queryRaw\`SELECT * FROM users WHERE id = ${id}\`` links `"users"` cleanly.
7. Cache round-trip test verifying `_CACHE_VERSION = 7`, `serialize_file_facts` / `deserialize_file_facts` symmetry, and deterministic Windows/POSIX output parity.

**PR 1 Exit Gate:** `pytest -q`, `mypy src/blastradius`, `ruff check src tests`, `python scripts/install_check.py --stdio`, `fullstack_eval.json` median `confirmed_f1 >= 0.9667`, `schema_overhead.est_tokens <= 964`, and 6/6 CI matrix green.

---

## 4. Sub-Plan 4B (PR 2): Dataclass, `TypedDict` & `NamedTuple` Precision Fix

**Goal:** Give `@dataclass` (and `@attrs`), `TypedDict`, and `NamedTuple` first-class schema modeling, AST diff reconciliation, and `additive_compatible` consumer filtering—eliminating passive `import` / read-only `type_ref` noise on hub data structures (like `FileFacts` in commit `42bf481693`) while keeping `breaking_change` 100% lossless.

### 4.1 Verified Root Cause on Commit `42bf481693` (`FileFacts`)

1. Commit `42bf481693` modified `@dataclass class FileFacts` in `src/blastradius/indexer.py` by adding three optional defaulted fields (`env_refs`, `state_accesses`, `contract_endpoints` via `field(default_factory=list)`).
2. In `v1.0.1`:
   - `fastapi_pydantic.py` skips `@dataclass FileFacts` (because `bases` is empty and it is not a `BaseModel`).
   - `_classify_ast_diff` in `verify_checks.py` returns `"body_only"` (if class signature line is unchanged) or `"signature_changed"`—it never emits additive dataclass classification.
   - `blast.py:_compute_blast_radius_full` only switches `max_depth` from `6` to `2` on `mutation_kind == "additive_compatible"` (`_max_depth_for_change`), then still runs `BlastGraph.get_reverse_dependencies`, which follows every `edge_type="import"` (`from blastradius.indexer import FileFacts`) and `edge_type="type_ref"` (`def build_graph(..., file_facts: dict[str, FileFacts])`), polluting predictions with read-only consumers like `architecture.py`, `graph.py`, `resolver.py`, `verify_checks.py`, and transitive depth-2 callers.

### 4.2 File-by-File Plan (PR 2)

| File | Action | Purpose & Size Budget |
| :--- | :--- | :--- |
| `src/blastradius/extractors/models.py` | Edit | Add `StructuredFieldInfo`, `StructuredTypeInfo`, `StructuredTypeUsage`, and `deserialize_structured_type` / `deserialize_structured_usage` (`< 400` lines). |
| `src/blastradius/extractors/structured_types.py` | Create | Pure Python AST extractor for `@dataclass`/`attrs`, `TypedDict`, `NamedTuple`, and usage classifications (`instantiate`, `unpack_or_serialize`, `subclass`, `annotation_only`, `attr_access`) (`< 400` lines). |
| `src/blastradius/indexer.py` | Edit | Add `structured_types` and `structured_usages` on `FileFacts`; call `extract_structured_types` inside `parse_python_source`. |
| `src/blastradius/cache.py` | Edit | Bump `_CACHE_VERSION = 8`; serialize/deserialize `structured_types` and `structured_usages`. |
| `src/blastradius/resolver.py` | Edit | Store `structured_types: dict[str, StructuredTypeInfo]` on `ResolutionResult`; emit `edge_type="structured_use"` (or `call`/`unpack` edge tags) when `StructuredTypeUsage` shows `unpack_or_serialize` (`asdict`, `fields`, `astuple`, `replace`, `**unpack`) across files. |
| `src/blastradius/graph.py` | Edit | Store `self._structured_types`; add additive-schema reverse dependency helper (or `edge_type` filter parameter on `get_reverse_dependencies` defaulting to full `_TRAVERSAL_EDGE_TYPES`!). |
| `src/blastradius/blast.py` | Edit | When `change_type == "schema_or_dto"` and `mutation_kind == "additive_compatible"` targeting a `StructuredTypeInfo`/`PydanticModelInfo`, prune passive `import`, read-only `type_ref`, and unchanged `pydantic_field` edges and cap depth at `1`; also enrich `get_symbol_context_result` with `structured_fields`. |
| `src/blastradius/verify_checks.py` | Edit | Extend `_classify_ast_diff` and `reconcile_change_types` for `"dataclass_schema_additive"` and `"dataclass_schema_breaking"`. |
| `benchmarks/eval_modes.py` | Edit | Keep baseline `v1_graph` (`change_type="signature"`) intact and add optional target-file AST routing (`--ast-route` or secondary `ast_routed` summary) that uses `_classify_ast_diff` solely on `target_file` `(parent_sha -> sha)` to supply realistic `change_type` + `mutation_kind`. |
| `references/output-schema.md` | Edit | Document optional `structured_fields` / `structured_kind` in `get_symbol_context` definitions. |
| `tests/test_v11_dataclass_precision.py` | Create | Comprehensive unit, fixture (`FileFacts`-style hub), `verify_edit_impact`, and `git-replay` `42bf481693` precision tests. |

### 4.3 Exact Data Contracts (`src/blastradius/extractors/models.py`)

```python
@dataclass(frozen=True)
class StructuredFieldInfo:
    """A typed field declared on a @dataclass, TypedDict, or NamedTuple."""

    name: str
    annotation: str
    has_default: bool
    kw_only: bool
    required: bool
    line: int


@dataclass(frozen=True)
class StructuredTypeInfo:
    """Metadata for a Python dataclass, TypedDict, or NamedTuple schema."""

    type_symbol: str
    kind: str  # "dataclass" | "typed_dict" | "named_tuple"
    bases: tuple[str, ...]
    fields: tuple[StructuredFieldInfo, ...]
    frozen: bool
    kw_only: bool
    total: bool


@dataclass(frozen=True)
class StructuredTypeUsage:
    """Consumer usage classification for a structured data type."""

    target_expr: str
    usage_kind: str  # "instantiate" | "unpack_or_serialize" | "subclass" | "annotation_only"
    enclosing_function: str
    file: str
    line: int
    positional_arg_count: int = 0
```

### 4.4 Extraction & AST Diff Rules (`structured_types.py` & `verify_checks.py`)

1. **Dataclass / Attrs (`kind="dataclass"`):**
   - Match decorators ending with `dataclass`, `attr.s`, `attrs.define`, `attrs.frozen`, `attrs.mutable`. Read class-level `frozen=` and `kw_only=` boolean keyword constants (or `frozen=True` for `attrs.frozen`).
   - Also recognize inheritance from an in-repo dataclass class resolved later (keep `bases` tuple on `StructuredTypeInfo`).
   - Inside class body: skip `ClassVar[...]` fields (`_expr_name` / subscript outer == `ClassVar` or `typing.ClassVar`); handle `_: KW_ONLY` sentinel (marks subsequent fields `kw_only=True`). For `field(...)` calls, `has_default` is `True` only when `default` or `default_factory` keyword is supplied; read `kw_only=True/False` keyword on `field(...)`. Note: plain `x: int = 5` has `has_default=True`, while bare `x: int` has `has_default=False`. `required = not has_default`.
2. **`TypedDict` (`kind="typed_dict"`):**
   - Match `ClassDef` with base `TypedDict` / `typing.TypedDict` / `typing_extensions.TypedDict`, reading class keyword `total=False` (default `total=True`), **plus** functional assignment form `UserDict = TypedDict("UserDict", {"id": int, ...}, total=...)`.
   - Handle `NotRequired[T]` and `Required[T]` annotation wrappers:
     - When `total=True`: `required = not is_not_required`
     - When `total=False`: `required = is_required`
     - Set `has_default = not required`.
3. **`NamedTuple` (`kind="named_tuple"`):**
   - Match `ClassDef` inheriting `NamedTuple` / `typing.NamedTuple`, plus `collections.namedtuple("Point", ["x", "y"])` / `typing.NamedTuple("Point", [...])`.
   - `has_default = stmt.value is not None`, `required = not has_default`.
4. **Consumer Usage Extraction (`StructuredTypeUsage`):**
   - `instantiate`: `ClassName(...)` calls (count positional `len(call.args)`). Also typed `TypedDict` dict literals (`cfg: MyTypedDict = {...}`).
   - `unpack_or_serialize`:
     - Calls to `dataclasses.asdict`, `dataclasses.astuple`, `dataclasses.fields`, `dataclasses.replace`, `dataclasses.is_dataclass`, `asdict`, `astuple`, `fields`, `replace` whose argument identifier has inferred type `Cls` or references `Cls` directly -> link target `Cls`!
     - `**` keyword unpacking into `Cls(**kwargs)` (`ast.keyword(arg=None, ...)`), or `TypedDict` dict spreading `{**typed_obj}` where variable annotation maps to `Cls`.
     - Tuple unpacking `a, b = pt` where `pt` has type `NamedTuple` (`Cls`).
     - Functions with an explicit `deserialize_*` / `serialize_*` pattern OR annotated return/arg using `**data` with `Cls(**...)` are already caught by `Call(Cls)`.
   - `annotation_only`: recorded passively via existing `ImportInfo` and `TypeRef` (explicit tracking lets resolver emit `"structured_use"` ONLY for `"unpack_or_serialize"` / constructor / subclass sites!).
5. **`verify_checks.py:_classify_ast_diff` & `reconcile_change_types`:**
   - Extend `_BREAKING_AST_CHANGES` with `"dataclass_schema_breaking"`.
   - Compare `pre.structured_types` vs `post.structured_types` (mirroring Pydantic checks right above line 215):
     - Removed type -> `"symbol_deleted"`.
     - Kind changed, `frozen` changed (`False <-> True`), `kw_only` changed at class level, or `total` changed -> `"dataclass_schema_breaking"`.
     - Existing field removed, annotation changed, `kw_only` flipped `False -> True`, `required` flipped `False -> True` -> `"dataclass_schema_breaking"`.
     - Required positional field order changed (`[f.name for f in m.fields if f.required and not f.kw_only]` mismatch) -> `"dataclass_schema_breaking"`.
     - New field added:
       - For `dataclass` / `typed_dict`: if `f_post.has_default` (or `not f_post.required`) -> additive candidate (`"dataclass_schema_additive"`), PROVIDED no earlier required positional field order shifted (`if positional non-defaulted fields changed` -> breaking; **note**: adding a new defaulted field *after* required fields or with `kw_only=True` keeps positional args valid!). If non-defaulted `required=True` field added -> `"dataclass_schema_breaking"`.
       - For `named_tuple`: adding **any** field changes tuple arity and breaks `a, b = nt` unpacking -> `"dataclass_schema_breaking"`!
   - In `reconcile_change_types` (`verify_checks.py:239`), align `"dataclass_schema_additive"` with `"pydantic_schema_additive"` (`change_type="schema_or_dto"` with `mutation_kind="additive_compatible"` matches cleanly with `mismatch = False`), and `"dataclass_schema_breaking"` triggers `needs_full_escalation = True` whenever queried narrowly (`additive_compatible` or `internal_body`).

### 4.5 Exact Additive Filtering Protocol (`graph.py` & `blast.py`) — Zero Breaking Regression Guard

**Non-negotiable invariant:** When `mutation_kind == "breaking_change"` or `change_type != "schema_or_dto"` (or when target symbol is **not** a `StructuredTypeInfo` or `PydanticModelInfo`), run the exact unchanged `v1.0.1` full `_TRAVERSAL_EDGE_TYPES` traversal up to `max_depth` (`6`, or `2` for `internal_body`).

When **and only when** ALL three conditions hold:
1. `change_type == "schema_or_dto"`
2. `mutation_kind == "additive_compatible"`
3. Every non-module target symbol in `source_defs` is a `StructuredTypeInfo(kind in ("dataclass", "typed_dict"))` or `PydanticModelInfo`:

Apply **Additive Schema Pruning**:
- Traverse reverse dependencies with `max_depth = 1` (direct affected consumers only—an additive optional defaulted field with unchanged types/attributes does not cascade to indirect callers of callers) and restrict traversed incoming edges to `{"call", "inheritance", "depends_inject", "api_contract", "structured_use"}` — **excluding** passive `"import"`, read-only `"type_ref"`, and unchanged-attribute `"pydantic_field"` edges!
  - What stays **in** `affected`:
    - Direct constructors (`FileFacts(...)` in `cache.py`, `indexer.py`, `ts_parser.py`, tests)
    - Explicit serialization / `asdict` / `fields` / `replace` / `**` unpackers (`structured_use` edges)
    - Subclasses (`inheritance` edges)
    - Any fastAPI DI / API contract referencing the schema (`depends_inject`, `api_contract`)
  - What is **pruned** from `affected`:
    - Pure `from blastradius.indexer import FileFacts` / `if TYPE_CHECKING:` modules with zero instantiation/serialization (`edge_type == "import"` only)
    - Read-only type annotations like `def build_graph(..., file_facts: dict[str, FileFacts])` (`edge_type == "type_ref"` only)
    - Unchanged attribute readers on existing fields (`edge_type == "pydantic_field"` only, on `additive_compatible`)
    - Indirect depth `>= 2` callers of consumers (e.g. callers of `deserialize_file_facts`)!
- Also refine `test_files` discovery (`BlastGraph.find_test_files`): continue linking tests that import, instantiate, or patch `FileFacts` directly (`source_defs` references), rather than pulling unrelated transitive tests.

### 4.6 PR 2 Tests & Commit `42bf481693` Benchmark Verification

Write `tests/test_v11_dataclass_precision.py` covering at minimum:
1. Mini hub-dataclass fixture modeled on `FileFacts`: `schema.py` defines `@dataclass class FileFacts` with required + defaulted fields; `serializer.py` calls `FileFacts(...)` and `asdict(...)`; `subclass.py` subclasses it; `viewer_a.py`, `viewer_b.py`, `viewer_c.py` only import `FileFacts` for `def render(f: FileFacts): return f.file` type annotations; `indirect_caller.py` calls `serializer.load()`.
   - Assert `change_type="schema_or_dto", mutation_kind="additive_compatible"` returns `serializer.py` and `subclass.py` in `affected` (`<= 1` depth) and **excludes** `viewer_a/b/c.py` and `indirect_caller.py`!
   - Assert `change_type="schema_or_dto", mutation_kind="breaking_change"` still returns `viewer_a/b/c.py` and `indirect_caller.py` (`100%` recall preservation).
2. `TypedDict` (`total=True` + `NotRequired[str]` vs `total=False` + `Required[str]`) extraction, AST diff classification, and additive vs breaking reconciliation.
3. `NamedTuple` extraction + verify adding any field classifies as `"dataclass_schema_breaking"`.
4. `@dataclass(kw_only=True)`, `_: KW_ONLY` sentinel, `field(default_factory=list)`, and `frozen=False -> True` flip detection in `verify_edit_impact`.
5. Replay check against commit `42bf481693`: verify AST diff on `42bf481693` classifies `FileFacts` as `"dataclass_schema_additive"` (or `ast_routed` `git_replay` run shows precision improvement from `0.2632` baseline on `42bf481693` without altering `fullstack_eval.json`).

**PR 2 Exit Gate:** `pytest -q`, `mypy src/blastradius`, `ruff check src tests`, `python scripts/install_check.py --stdio`, `fullstack_eval.json` median `confirmed_f1 >= 0.9667`, `42bf481693` precision substantially higher than `0.2632` under AST routing / additive query, 6/6 CI matrix green.

---

## 5. Sub-Plan 4C (PR 3): Next.js App Router Server Actions (`"use server"`)

**Goal:** Treat Next.js Server Actions as first-class RPC boundaries: extract module-level and inline `"use server"` actions plus UI/form/hook invocation sites, link them cleanly with `"server_action"` edges and `"rpc"` contracts, stop misreporting valid Client Component -> Server Action imports as `BoundaryViolation`s, and flag illegal mixes (`"use client"` + `"use server"`).

### 5.1 Verified Root Cause in `v1.0.1`

- In `src/blastradius/extractors/nextjs_react.py` (lines 78–102): top-level `"use server"` directive prologues set `is_server = True` identically to importing `_SERVER_ONLY_IMPORTS` (`"server-only"`, `"next/headers"`, `"fs"`, `"prisma"`, `"drizzle-orm"`, etc.).
- In `src/blastradius/extractors/nextjs_resolver.py` (lines 200–224): `resolve_nextjs_react` runs BFS from every `is_client_component` file and flags **any** reachable file with `is_server_module == True` as a `BoundaryViolation`, falsely condemning `"use client"` -> `"use server"` action imports while missing `<form action={...}>` / `useActionState(...)` connections.

### 5.2 File-by-File Plan (PR 3)

| File | Action | Purpose & Size Budget |
| :--- | :--- | :--- |
| `src/blastradius/extractors/models.py` | Edit | Add `ServerActionDef`, `ServerActionRef`, `deserialize_server_action_def`, `deserialize_server_action_ref` (`< 450` lines total). |
| `src/blastradius/extractors/nextjs_server_actions.py` | Create | Pure Tree-sitter extractor for `"use server"` directives, exported/inline action definitions, form/hook/call invocation sites, + `resolve_server_actions(...)` helper (`< 400` lines). |
| `src/blastradius/extractors/nextjs_react.py` | Edit | Separate `has_use_server` from `is_server_module`; delegate Server Action def/ref extraction to `nextjs_server_actions.py` (`< 350` lines). |
| `src/blastradius/extractors/nextjs_resolver.py` | Edit | Call `resolve_server_actions(...)` to emit `"server_action"` edges & RPC `ContractEndpoint`s; fix boundary BFS to stop cleanly at legal `has_use_server` modules while flagging illegal `"use client"` + `"use server"` mixes (`< 400` lines). |
| `src/blastradius/indexer.py` | Edit | Add `has_use_server: bool = False`, `server_action_defs: list[ServerActionDef]`, `server_action_refs: list[ServerActionRef]` to `FileFacts`. |
| `src/blastradius/ts_parser.py` | Edit | Populate `has_use_server`, `server_action_defs`, `server_action_refs` from `NextJsExtraction`. |
| `src/blastradius/cache.py` | Edit | Bump `_CACHE_VERSION = 9`; serialize/deserialize new Server Action fields cleanly. |
| `src/blastradius/graph.py` | Edit | Add `"server_action"` to `_TRAVERSAL_EDGE_TYPES` and to function `allowed_types` inside `BlastGraph.get_callers`. |
| `references/output-schema.md` | Edit | Document `"server_action"` RPC edge/contract support and refined `boundary_violations` semantics. |
| `tests/test_v11_server_actions.py` | Create | Comprehensive unit + App Router fixture tests for module actions, inline actions, form/hook bindings, boundary accuracy, and cache parity. |

### 5.3 Exact Data Contracts (`src/blastradius/extractors/models.py`)

```python
@dataclass(frozen=True)
class ServerActionDef:
    """A Next.js 'use server' module export or inline Server Action definition."""

    action_name: str
    symbol: str
    kind: str  # "module_action" | "inline_action"
    is_exported: bool
    is_default: bool
    is_async: bool
    file: str
    line: int


@dataclass(frozen=True)
class ServerActionRef:
    """A call, form action, button formAction, or React hook binding to a Server Action."""

    action_expr: str
    trigger_kind: str  # "direct_call" | "form_action" | "button_form_action" | "use_action_state" | "use_form_state"
    enclosing_function: str
    file: str
    line: int
    snippet: str = ""
```

Add `deserialize_server_action_def` and `deserialize_server_action_ref` to `models.py`. On `FileFacts` (and `NextJsExtraction`), add `has_use_server: bool = False` distinctly from `is_server_module: bool = False`.

### 5.4 Server Action Extraction & Resolution Rules (`nextjs_server_actions.py`)

1. **Module-Level `"use server"` Actions (`kind="module_action"`):**
   - Scan leading top-level statements (`expression_statement > string`) skipping comments until the first non-directive statement. Set `has_use_server = True` when `"use server"` (or `'use server'`) is present; do **not** fold that directive into `is_server_module` (keep `is_server_module = True` for modules importing `_SERVER_ONLY_IMPORTS`).
   - Inside a `has_use_server` file, record all top-level exported functions (`export async function createOrder(...)`, `export default async function ...`, `export const createOrder = async (...) => { ... }`, `export { createOrderImpl as createOrder }`) as `ServerActionDef` with exact `symbol = f"{mod_prefix}.{export_name}"` (matching the `Definition.qualified_name` produced by `ts_parser.py` so reverse BFS hits the real node!). Track `is_default=True` for `export default`.
2. **Inline `"use server"` Actions (`kind="inline_action"`):**
   - Walk every `function_declaration`, `arrow_function`, and `function_expression` body. Check if the first non-comment child statement inside its `statement_block` is `expression_statement > string == "use server"`.
   - Record `ServerActionDef(action_name=name, symbol=qname, kind="inline_action", ...)`.
3. **Action Consumer Sites (`ServerActionRef`):**
   - `<form action={fn}>`: `jsx_opening_element` / `jsx_self_closing_element` with lowercase tag name `"form"` and `jsx_attribute` `"action"` whose `jsx_expression` evaluates to identifier/member `fn` (`_callee`). Record `trigger_kind="form_action"`.
   - `<button formAction={fn}>` / `<input formAction={fn}>`: `jsx_attribute` `"formAction"` with identifier/member expression `fn`. Record `trigger_kind="button_form_action"`.
   - React hook bindings (`useActionState(fn, init)` / `useFormState(fn, init)`): record arg0 as `trigger_kind="use_action_state"` or `"use_form_state"`. **Crucial Alias Rule:** if bound via `const [state, formAction, isPending] = useActionState(createOrder, initialState)`, record `formAction -> createOrder` in the function scope's local alias map so `<form action={formAction}>` also resolves directly to `createOrder`!
   - Direct call & transition invocation: if `await createOrder(...)` or `startTransition(() => createOrder(...))` invokes an expression referencing a known Server Action (or candidate imported symbol resolved in `resolve_server_actions`!), emit/resolve `ServerActionRef(..., trigger_kind="direct_call")`. (Resolve candidate `facts.calls` + explicit `ServerActionRef`s in `resolve_server_actions` so `await createOrder(data)` gets upgraded cleanly to `"server_action"` alongside `<form action={createOrder}>`!).
4. **Cross-File Resolution & RPC Contracts (`resolve_server_actions`):**
   - Resolve `ref.action_expr` in order:
     1. Same-file inline/module `ServerActionDef` by `action_name` (supports inline Server Actions inside Server Components).
     2. Cross-file via `resolve_symbol(ref.action_expr, posix_file)` + fallback `import_map` check for `default` imports (`import submitOrder from "./actions"` -> matches `ServerActionDef(file=tgt_file, is_default=True)`).
     3. Strictly verify the target `(tgt_qn, tgt_file)` belongs to the `ServerActionDef` registry before emitting `"server_action"` (never emit `"server_action"` for normal helper functions or ordinary React components).
   - For each verified consumer `ref` -> `action_def`:
     - Emit `ResolvedEdge(source_file=posix_file, source_name=caller_qn, source_line=ref.line, target_file=action_def.file, target_name=action_def.symbol, edge_type="server_action", confidence=conf, snippet=ref.snippet)`.
     - When `posix_file != action_def.file`, also emit paired `"rpc"` `ContractEndpoint`s (`path=f"server_action://{action_def.file}#{action_def.action_name}"`, `method="RPC"`) in `extra_client_endpoints` / `resolved_routes` so cross-boundary Server Actions appear in `get_blast_radius(...).contracts` and `risk.py` (`api_contract` RPC endpoint exposure)!
5. **Refined Boundary Violation Semantics (`nextjs_resolver.py:200-224`):**
   - Check every `ts_import_graph` traversal from `facts.is_client_component`:
     - If `nxt_facts.has_use_server` and not `nxt_facts.is_client_component`: **valid Server Action import!** Do **not** append `BoundaryViolation` and do **not** traverse further into `nxt`'s server-only imports (`prisma`, `next/headers`, `fs`, etc.).
     - If `nxt_facts.is_server_module` and not `nxt_facts.has_use_server`: **illegal client->server import!** Emit `BoundaryViolation(client_file=posix_file, server_file=nxt, import_chain=nxt_chain, severity="high", reason="Client component imports server-only module")`.
   - Also check single-file directive conflicts:
     - If `facts.is_client_component` AND (`facts.has_use_server` OR `any(d.kind == "inline_action" for d in facts.server_action_defs)`): emit `BoundaryViolation(client_file=posix_file, server_file=posix_file, import_chain=(posix_file,), severity="high", reason="Client component cannot contain top-level or inline 'use server' directives")`.

### 5.5 PR 3 Tests (`tests/test_v11_server_actions.py`) & Exit Gate

Write `tests/test_v11_server_actions.py` covering at minimum:
1. Top-level `"use server"` file (`actions.ts`) exporting async `createOrder`, default action, and arrow const action + internally importing `@prisma/client` / `next/headers`: imported by `"use client"` form component using `<form action={createOrder}>`, `<button formAction={...}>`, `useActionState(createOrder, ...)`, alias `<form action={formAction}>`, and `await createOrder(...)`.
   - Assert **zero** false `BoundaryViolation`s.
   - Assert `get_blast_radius("app/actions.ts", ...)` returns the Client Component with `confidence="direct"`, `edge_type="server_action"`, and `contracts` surfaces the RPC contract.
   - Assert `get_symbol_context("createOrder")` lists the UI form and hook callers.
2. Inline `"use server"` inside Server Component `page.tsx` with `<form action={submitInline}>`: resolves within file (`edge_type="server_action"`), **not** flagged as boundary violation.
3. Regression negative boundary tests:
   - `"use client"` importing `lib/db.ts` (imports `server-only` or `@prisma/client` without `"use server"`) **still** emits high-severity `BoundaryViolation`.
   - `"use client"` file containing inline `"use server"` (or both directives) emits `BoundaryViolation`.
4. Combined 4A + 4C integration test: editing `schema.prisma` (`model Order`) traverses `"db_contract"` -> `"use server"` action `createOrder` -> `"server_action"` -> Client Component form cleanly across 2 hops!
5. Cache round-trip test verifying `_CACHE_VERSION = 9` and cross-platform CRLF/BOM parity.

**PR 3 Exit Gate:** `pytest -q`, `mypy src/blastradius`, `ruff check src tests`, `python scripts/install_check.py --stdio`, `evals`, `fullstack_eval.json` median `confirmed_f1 >= 0.9667`, 6/6 CI matrix green.

---

## 6. Critical Trapdoors & Verification Checklist

| Trapdoor | Concrete Failure Mode | Built-In Safeguard in This Plan |
| :--- | :--- | :--- |
| `.prisma` routed into Python AST | `parse_file` falls through `language != "typescript"` to `parse_python_source`, failing with `parse_error_stale`. | Route `"prisma"` explicitly in `language_for_file`, `module_path_for_file`, and `parse_file` (`indexer.py`) to `parse_prisma_schema`. |
| Unindexed `model User` spans | `find_definitions_at_lines("prisma/schema.prisma", line)` returns only module node instead of `model User`. | `parse_prisma_schema` emits `Definition(kind="db_model", line_start, line_end)` for every `model` block. |
| Prisma `@@map` vs delegate mismatch | TS runs `prisma.user.findMany`, SQL/Python queries table `"users"`. | Link both Prisma delegate (`user`) and SQL table (`@@map("users")`) to one canonical `TABLE:users` contract hub in `db_resolver.py`. |
| Symmetric `query <-> query` DB fan-out | Editing one `SELECT * FROM users` endpoint flags every other unrelated `SELECT` endpoint. | Consumers point *into* `TABLE:<name>`; only schema defs and migrations have transparent `db_contract_slot` outgoing links to `BlastGraph` targets. |
| Raw SQL string false positives | Docstrings or log text `"select item from list"` parsed as SQL query. | Only inspect arguments to explicit SQL execution sinks (`text`, `execute`, `fetch*`, `sql\`...\``, `$queryRaw*`, `query`, `raw`). |
| Destructuring `NamedTuple` | Treating field addition on `NamedTuple` as `additive_compatible` breaks tuple unpacking `a, b = nt`. | Classify any `NamedTuple` field addition/change as `"dataclass_schema_breaking"` in `_classify_ast_diff`. |
| Breaking schema regression | Filtering `import`/`type_ref` unconditionally hurts Pydantic/dataclass `breaking_change` recall. | Only filter passive `import`/`type_ref` + cap depth `<= 1` when `change_type == "schema_or_dto"` AND `mutation_kind == "additive_compatible"` on `StructuredTypeInfo`/`PydanticModelInfo`. |
| Virtual hub / slot leak | Returning `"TABLE:users"` or `"dataclass#..."` inside `affected` list. | Exclude `"db_table_slot"` nodes alongside `"module"`, `"jsx_prop_slot"`, `"pydantic_field_slot"` inside `BlastGraph.get_reverse_dependencies`. |
| `"use server"` mixed with `server-only` | `is_server_module = True` on `"use server"` causes false `BoundaryViolation`s in `nextjs_resolver.py`. | Separate `has_use_server` from `is_server_module`; stop client BFS cleanly at valid `has_use_server` modules while preserving `server-only` / `prisma` violation checks. |
| Stale cache across PRs | Old `cache.json` missing new `FileFacts` fields causes `KeyError` / missed edges. | Monotonic `_CACHE_VERSION` bump in every PR (`6 -> 7 -> 8 -> 9`) plus matching `models.py` deserializers. |

---

## 7. Stage 4 Definition of Done & `v1.1.0` Release Checklist

Stage 4 (`4A` PR #3, `4B` PR #4, `4C` PR #5) is merged to `main` and synced for `v1.1.0` release:

1. **Test, Type, Lint & Install Verification (Local Windows + 6/6 GitHub Actions CI Matrix):**
   - [x] `.venv\Scripts\python.exe -m pytest -q` (`127 passed, 4 skipped` on Windows Python 3.14.5)
   - [x] `.venv\Scripts\python.exe -m mypy src/blastradius` (`0` errors across `38` source files under strict Python 3.10 settings)
   - [x] `.venv\Scripts\python.exe -m ruff check src tests scripts evals benchmarks` (`0` errors)
   - [x] `.venv\Scripts\python.exe scripts/install_check.py --stdio` (`0` errors; verifies 5 consolidated MCP tools + live stdio round-trip)
   - [x] All new modules `< 400` lines; `git status` clean with zero scratch/cache artifacts.
2. **Quantitative Non-Regression & Precision Gates (`benchmarks/run.py`):**
   - [x] `fullstack_eval.json`: `schema_overhead.tool_count == 5`, `schema_overhead.est_tokens == 964 <= 964`, median `confirmed_f1 == 0.9667 >= 0.9667`.
   - [x] `git_replay_eval.json`: `42bf481693` (`FileFacts`, `actual_change = "dataclass_schema_additive"`): `v1_graph` P=`0.3846` / R=`0.7143` / F1=`0.5000` / TestR=`1.0000` vs `ast_routed` P=`1.0000` / R=`0.2857` / F1=`0.4444` / TestR=`1.0000` (with mapped `test_files` preserved under additive pruning).
3. **Documentation & Release (`v1.1.0` + `v1.1.1`):**
   - [x] Synced `references/output-schema.md`, `SKILL.md`, `references/limitations.md`, `README.md`, and `plan.md` with observed post-Stage-4 counts and platform annotations.
   - [x] `v1.1.0` released to PyPI and smoke-verified (`BlastRadius 1.1.0 doctor [OK]`).
   - [ ] `v1.1.1` patch on `release/v1.1.1`: D1–D6 correctness, inheritance, schema-qualifier, Alembic/SQLAlchemy, test-recall preservation, and honest metrics/docs sync (`pyproject.toml` + `__init__.py` bumped to `1.1.1`).
