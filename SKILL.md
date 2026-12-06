---
name: blastradius
description: >-
  Check BlastRadius once before changing a signature, prop, schema, route,
  dependency binding, export, or shared behavior. Skip literal-only styling and
  copy edits. Use for multi-file/shared-symbol impact, call sites, transitive
  downstream dependencies, risk, blind spots, affected tests, and browser/Node/
  Python stack traces; if BlastRadius is unavailable, continue with search and
  tests.
---

# BlastRadius

<!-- blastradius:start --> Check BlastRadius once before changing a signature, prop, schema, route, dependency binding, export, or shared behavior. Skip literal-only styling and copy edits. If unavailable, continue with search and tests. <!-- blastradius:end -->

Before editing shared code, find everything the change touches and which tests verify it.

## When to Use These 5 Tools

1. **Before changing a signature, return type, Pydantic/dataclass/TypedDict/NamedTuple model, DB/ORM model or Prisma schema, JSX prop, Next.js Server Action, or shared function** -> call `get_blast_radius(filepath, modified_lines, change_type="signature", mutation_kind="breaking_change")` (or `change_type="internal_body"` / `mutation_kind="additive_compatible"` for narrower depth). Inspect `affected`, `test_files`, `risk_score`, `contracts`, `blind_spots`, `boundary_violations`, and `edit_scope`. If `edit_scope` is present, restrict edits to `editable_line_span` and top-level imports.
2. **Before renaming or inspecting a symbol's schema, JSX props, or callers** -> call `get_symbol_context(symbol, scope="repo", include_body=False)`. If `ambiguous` is `true`, inspect `grouped_callers` and re-query with the qualified name.
3. **After editing files and running tests** -> call `verify_edit_impact(filepath=..., diff_text=..., test_output=..., record_calibration=True)` to check `diff_containment_warnings`, AST-derived `change_type_mismatch_warnings`, optional `basedpyright`/`tsc` `typecheck_diagnostics`, and test recall.
4. **When a developer pastes a browser, React, Node.js, or Python stack trace** -> call `trace_error(traceback_text)` to map in-repo frames to definitions, direct callers, and tests.
5. **When inspecting repo structure or risk calibration** -> call `get_architecture_view(view="summary")` (or `"entry_points"`, `"core_modules"`, `"shared_utilities"`, `"critical_paths"`, `"module_boundaries"`, `"circular_dependencies"`, `"layers"`, `"calibration"`).

Skip BlastRadius for purely local edits inside one function body (such as renaming a local variable or adding a log statement), literal-only styling, and copy edits.

## Reading Results & Confidence Tags

Dependencies are sorted deterministically (`direct`, then `via-import`, then `name-match-only`), with Layer 1 (`depth == 1`) direct callers prioritized and Layer 2 overflow packed into `layer_2_modules` (`truncated: bool`) within `max_tokens`.

- `direct`: Confirmed via static import, DI (`Depends`), API contract, JSX prop, or call/type resolution. Check and update these sites.
- `via-import`: Reachable transitively through calls, inheritance, barrel re-exports, or `jest.mock`/`vi.mock`. Verify whether the change propagates.
- `name-match-only`: Candidate to verify, not proof. BlastRadius saw an unresolved attribute call or string reference matching the symbol name; inspect these sites manually rather than assuming a dependency.

## Completeness Guarantee & Limits

BlastRadius lists supported constructs in files it successfully indexed (`.py`, `.ts`, `.tsx`, `.js`, `.jsx`, `.prisma`). It tracks static DB/ORM contracts (SQLAlchemy, Prisma, Drizzle, literal SQL sinks) and Next.js `"use server"` Server Actions, but cannot see dynamic dispatch (`getattr`, `eval`, `importlib`, dynamic `import(expr)`), `**kwargs` pass-throughs, JSX `{...props}` spreads, `: any` / `as any` casts, dynamic SQL query builders, or computed URLs—these are surfaced explicitly under `blind_spots` when statically detected in target or Layer 1 files. Treat results as a complete static starting point, not proof that nothing else can break, and always run the returned `test_files`.
