---
name: blastradius
description: >-
  Check call sites, transitive downstream dependencies, and affected tests
  before editing shared Python functions, classes, methods, or signatures. Use
  when planning multi-file edits, changing function signatures or return types,
  renaming shared symbols, or answering "what will break if I change X?" Do NOT
  trigger on trivial single-function local edits such as renaming a local
  variable or tweaking formatting inside one function body.
---

# BlastRadius

Before editing shared code, find everything the change touches and which tests verify it.

## When to Use These Tools

Call BlastRadius **before** modifying a shared Python symbol so you update all callers and tests in one pass instead of discovering failures across multiple test runs:

1. **Before changing a signature, return type, or shared behavior** -> call `get_blast_radius(filepath, modified_lines)` using the line or line range you plan to change (e.g., `42`, `[42, 43]`, or `"40-55"`).
2. **Before renaming or auditing usages of a specific symbol** -> call `get_symbol_callers(symbol_name)` (accepts `module.Class.method`, `Class.method`, or a bare name).
3. **When you only need a function or class contract without reading the whole file** -> call `get_type_definition(symbol)` for its signature, decorators, parameter/return annotations, and first docstring line.

**Skip BlastRadius** for purely local edits inside a single function (for example, renaming a local variable, adding a log line, or fixing an internal branch that does not alter parameters, return value, or raised exceptions).

## Reading Results & Confidence Tags

Every returned dependency includes a `confidence` tag. Results are sorted with highest confidence first (`direct`, then `via-import`, then `name-match-only`) before applying the 50-item cap (`truncated: bool`).

- **`direct`**: Confirmed via static import and call/type-reference resolution. Check and update these call sites.
- **`via-import`**: Reachable transitively through call, inheritance, or re-export chains (for example, a CLI handler calling a route that calls your target function). Verify whether the behavior change propagates.
- **`name-match-only`**: **Candidate to verify, not proof.** BlastRadius saw an unresolved attribute call (such as `obj.save()` without a statically known type for `obj`) or string reference matching the symbol name. Inspect these sites yourself before editing or skipping them.

If `ambiguous` is `true` on `get_symbol_callers`, multiple definitions share that bare name—check `grouped_callers` and re-query with the qualified name if needed.

If `truncated` is `true`, there are more matches than the 50-item cap (`total_callers` or `total_affected` shows the full count). Narrow `scope` on `get_symbol_callers` or inspect high-confidence items first.

## Completeness Guarantee & Limits

BlastRadius lists everything statically visible in the Python repository. It **never** silently drops statically visible matches to make a list shorter.

However, static AST analysis **cannot** see:
- Dynamic dispatch (`getattr(obj, name)()`, `globals()[name]()`)
- String-based lookups (`mock.patch("pkg.mod.fn")`, except as `name-match-only` candidates)
- Runtime monkeypatching, metaclass-generated methods, or decorators that alter signatures
- Pytest fixtures injected purely by parameter name
- Cross-package callers outside the repository

Treat the returned list as a **complete starting point for static dependencies**, never as proof that nothing else can break. Always run the affected test files returned in `test_files` (plus the broader suite when making risky changes).
