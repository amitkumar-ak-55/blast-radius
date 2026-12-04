# Known Limitations

BlastRadius lists everything statically visible in the repo. It cannot see:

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

The completeness guarantee is: nothing that is statically visible in the repo's source files is missing from the results. Results tagged `name-match-only` are candidates that share a name with the target symbol but could not be confirmed through import or call resolution.
