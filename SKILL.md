---
name: blastradius
description: >-
  Check call sites, transitive downstream dependencies, and affected tests
  before editing shared Python or TypeScript/TSX functions, classes, methods,
  types, or signatures, and map browser/Node/Python stack traces with trace_error.
  Use when planning multi-file edits, changing signatures or return types,
  renaming shared symbols, tracing pasted error stacks, or answering "what will
  break if I change X?" Do NOT trigger on trivial single-function local edits such
  as renaming a local variable or tweaking formatting inside one function body.
---

# BlastRadius

Before editing shared code, find everything the change touches and which tests verify it.

## When to Use These Tools

Call BlastRadius before modifying a shared Python, TypeScript, TSX, or JS/JSX symbol (or when diagnosing a pasted stack trace) so you update all callers and tests in one pass instead of discovering failures across multiple test runs:

1. Before changing a signature, return type, interface, or shared behavior -> call `get_blast_radius(filepath, modified_lines)` using the line or line range you plan to change (e.g., `42`, `[42, 43]`, or `"40-55"`).
2. Before renaming or auditing usages of a specific symbol -> call `get_symbol_callers(symbol_name)` (accepts `module.Class.method`, `Class.method`, or a bare name).
3. When you only need a function, class, interface, or type contract without reading the whole file -> call `get_type_definition(symbol)` for its signature, decorators, parameter/return annotations, and first docstring line.
4. When a developer pastes a browser, React, Node.js, or Python stack trace -> call `trace_error(traceback_text)` to map in-repo frames to their enclosing definitions, direct callers, and affected tests without reading full files.
5. When planning structural refactors or inspecting codebase architecture -> call `get_architecture_view(view="summary")` (or `"entry_points"`, `"core_modules"`, `"shared_utilities"`, `"critical_paths"`, `"module_boundaries"`, `"circular_dependencies"`, `"layers"`).
6. Before making a risky change or auditing implicit coupling -> call `assess_change_risk(filepath, modified_lines)` for a 0–100 explainable risk score, or `get_hidden_contracts(filepath=None, scope="repo")` for shared env keys, mutated module globals, and HTTP/RPC endpoint contracts.
7. After making an edit and running tests -> call `verify_edit_impact(filepath=..., diff_text=..., test_output=..., record_calibration=True)` to compare actual changed files and failing tests against BlastRadius predictions, or `get_calibration_status()` to inspect calibrated factor weights.

Skip BlastRadius for purely local edits inside a single function (for example, renaming a local variable, adding a log line, or fixing an internal branch that does not alter parameters, return value, or raised exceptions).

## Reading Results & Confidence Tags

Every returned dependency includes a `confidence` tag. Results are sorted with highest confidence first (`direct`, then `via-import`, then `name-match-only`) before applying the 50-item cap (`truncated: bool`).

- `direct`: Confirmed via static import and call/type-reference resolution. Check and update these call sites.
- `via-import`: Reachable transitively through call, inheritance, or re-export chains (for example, a CLI handler calling a route that calls your target function). Verify whether the behavior change propagates.
- `name-match-only`: Candidate to verify, not proof. BlastRadius saw an unresolved attribute call (such as `obj.save()` without a statically known type for `obj`) or string reference matching the symbol name. Inspect these sites yourself before editing or skipping them.

If `ambiguous` is `true` on `get_symbol_callers`, multiple definitions share that bare name—check `grouped_callers` and re-query with the qualified name if needed.

If `truncated` is `true`, there are more matches than the 50-item cap (`total_callers` or `total_affected` shows the full count). Narrow `scope` on `get_symbol_callers` or inspect high-confidence items first.

## Completeness Guarantee & Limits

BlastRadius lists everything statically visible in the repository (`.py`, `.ts`, `.tsx`, `.js`, `.jsx`). It never silently drops statically visible matches to make a list shorter.

However, static AST / tree-sitter analysis cannot see:
- Dynamic dispatch (`getattr(obj, name)()`, `globals()[name]()`, `obj[key]()`, dynamic `import(expr)`)
- String-based lookups (`mock.patch("pkg.mod.fn")`, except as `name-match-only` candidates)
- Runtime monkeypatching, metaclass-generated methods, `Proxy` traps, or decorators that alter signatures
- Minified browser stack traces lacking source-mapped file paths (`trace_error` skips external/unmapped frames)
- Pytest fixtures injected purely by parameter name
- Cross-package callers outside the repository (`site-packages`, `node_modules`)

Treat the returned list as a complete starting point for static dependencies, never as proof that nothing else can break. Always run the affected test files returned in `test_files` (plus the broader suite when making risky changes).
