# Known Limitations

BlastRadius guarantees results only for supported constructs in files it successfully indexed. It does not claim to list everything statically visible in the repository: files that are non-UTF-8, binary, exceed 1 MB, or fail to parse without a valid last-known-good snapshot are reported in warnings or `stale_files`, and their edges are omitted. When a parse error preserves last-known-good facts, that preservation is reported explicitly. Within successfully indexed files, supported Python and TS/JS constructs (imports, calls, re-exports, inheritance, type references, FastAPI routes/dependencies, Next.js/React references, DB contracts, env keys, and server actions) are reported with an explicit confidence tag:

- `direct`: the target was confirmed through an import, local definition, inheritance chain, or another language-aware resolution path.
- `via-import`: the target was reached through a resolved re-export or inherited method chain.
- `name-match-only`: the target shares a name but could not be confirmed through import or call resolution; treat it as a candidate to verify, not proof.

Ordinary `call`, `import`, `re_export`, `inheritance`, and `type_ref` edges never cross the Python/TypeScript-JavaScript boundary. Cross-language impact is reported only through `api_contract`, `db_contract`, and `server_action` contracts.

When static evidence is ambiguous, BlastRadius reports an explicit warning or blind spot instead of inventing an edge. Local parameters and variables that shadow an imported name suppress calls to that import. The same qualified name declared by distinct files is recorded as a graph identity collision and reported with an ambiguity warning while the first declaration is kept. Repeated FastAPI router mounts retain every mounted prefix and emit a multiple-prefix warning. A re-export chain that exceeds the deterministic work cap emits an incomplete-resolution warning.

The remaining boundaries below are single-owner: no other part of the system resolves these constructs.

- **Dynamic dispatch:** `getattr(obj, method_name)()` or `globals()[name]()`.
- **String-based lookups:** `unittest.mock.patch("pkg.module.func")`, Django URL configs by string path.
- **Reflection and metaprogramming:** Metaclasses that generate methods, `__getattr__` overrides.
- **Decorators that change signatures:** Decorators that wrap a function and change its parameter list.
- **Monkeypatching:** Runtime replacement of functions or methods.
- **Pytest fixture injection:** Fixtures injected by parameter name, not by import.
- **Dynamic TS/JS imports & reflection:** `import(expr)`, computed property calls (`obj[key]()`), or runtime `Proxy` handlers.
- **Minified or unmapped stack traces:** `trace_error` requires source-mapped file paths (`webpack://`, Vite `/src/...`, or repository file paths); bundled production line numbers without source paths cannot be mapped accurately.
- **Untyped JS objects:** Unannotated object/method calls in JS or `any`-typed TS appear as `name-match-only` candidates rather than confirmed edges.
- **Dynamic config, SQL, & runtime URLs:** `get_blast_radius` and `get_symbol_context` extract literal env key names (`os.environ["KEY"]`, `os.getenv("KEY")`, `process.env.KEY`), static module globals, literal/parameterized route strings, SQLAlchemy/Prisma/Drizzle models, and explicit SQL execution sinks (`text`, `execute`, `$queryRaw`, `query`); dynamic keys (`os.environ[var]`, `ConfigParser`), dynamically assembled SQL strings, and computed URLs (`fetch(baseUrl + path)`) are outside static visibility.
- **Post-edit test verification:** `verify_edit_impact` parses unified diffs and `pytest`/`vitest`/`jest` text output statically without executing arbitrary test runners; missed breakages caused by runtime dispatch or external state are reported as `not_statically_visible`.
- **Cross-schema table collisions when unqualified:** Explicit `schema.table` qualifiers (`public.users` vs `audit.users`) are preserved and isolated, but an unqualified table reference (`users`) matches a single unambiguous or unqualified table as `name-match-only`.
- **Dynamic Alembic/Server Action factories & `NamedTuple` positional unpacking:** Dynamically generated Alembic ops (`op.execute(f"...")`) or Server Action factory wrappers appear as `blind_spots` rather than resolved contracts; `NamedTuple` (`typing.NamedTuple` / `namedtuple(...)`) field additions are always treated as positional-breaking (`dataclass_schema_breaking`).
- **Cross-package resolution:** Symbols from installed third-party packages (`site-packages`, `node_modules`) outside the repo.
- **Config resolution:** `tsconfig.json`/`jsconfig.json` `paths` and `baseUrl` are honored, including repo-contained nested configs; `extends` chains, `references`, and Node `package.json` `exports` are not resolved.

Completeness is therefore scoped to supported constructs in successfully indexed files. Omitted files, unresolved re-export chains, ambiguous graph identities, repeated router mounts, and unsupported constructs are surfaced as warnings, `blind_spots`, or `name-match-only` candidates rather than silently guessed.
