---
name: blastradius
description: >-
  Pre-edit GPS for multi-file, shared-symbol, schema, or HTTP-route edits. Call
  get_blast_radius(symbol=..., view="plan") before rg/Read. Skip for purely local edits.
---

# BlastRadius

<!-- blastradius:start --> Before rg or editing any function, class, method, prop, schema, or HTTP route, call get_blast_radius(symbol=..., view="plan") first. When view="plan" returns direct_callers_complete: true, trust the listed direct caller files and jump straight to inspecting/editing them—do NOT run repo-wide rg to rediscover direct callers (only use targeted search for non-code strings, configs, or docs if needed). Skip verify_edit_impact when BlastRadius's Stop hook is active. Use native search/editing for purely local single-function or styling edits. <!-- blastradius:end -->

## Pre-Edit GPS Workflow (`view="plan"`)

1. **Before running `rg` or `grep` on a shared symbol, schema, JSX prop, or HTTP route**, call:
   `get_blast_radius(symbol="<NameOrClass.method or METHOD /route/path>", view="plan")`
   - You do **not** need `filepath` or `modified_lines` upfront when passing `symbol`.
   - For HTTP routes, prefer `METHOD /route/path` (e.g., `GET /manage/admin/discord-bot/config` or `GET /user/pats`; `/api/` prefixes are normalized automatically, and router-prefix routes aggregate prefix consumers). If `ambiguous: true` is returned, re-call with one exact `METHOD /route/path` candidate.
   - Use `plan.edit_order` (`backend -> barrel_shared -> frontend -> tests`) as your edit checklist.
2. **Trust `plan.scan_summary`:**
   - When `blind_spots == 0`, skip `rg` for indexed code callers (`.py/.ts/.tsx/.js/.jsx/.prisma`).
   - Only run a targeted `rg` on non-code files (`.json/.yaml/.md`) or dynamic strings if changing an external route/string contract.
3. **Skip `verify_edit_impact` when BlastRadius's Stop hook is active** (Claude Stop hook or Codex Stop hook automatically checks contracts at handoff). Call `verify_edit_impact` only in hookless environments or when checking explicit `typecheck_diagnostics` / `test_output`.
4. **Skip BlastRadius** for purely local edits inside one function body (local variable rename, log line, CSS/copy tweak).

## Tool & Output Profiles

- **Tool profiles (`blastradius serve --profile full|core`):** `full` (default) exposes all 5 tools; `core` exposes `get_blast_radius` and `verify_edit_impact`.
- **Output profiles (`blastradius serve --output-profile full|compact`):** `compact` emits lean responses; with `view="plan"`, `plan` is the sole carrier of call sites with adaptive snippets (`window -> one_line -> location`).
- **Claude Code hooks (`blastradius init --agent claude`):** Installs a `< 50 ms` symbol-scoped `PreToolUse` (`Edit|Write|MultiEdit`) GPS hook and a `Stop` contract-check hook.

## Confidence Tags & Limits

- `direct`: Confirmed via static import, DI (`Depends`), API contract, JSX prop, or call/type resolution. Update these sites.
- `via-import`: Reachable transitively through calls, inheritance, or barrel re-exports. Verify propagation.
- `name-match-only`: Candidate to verify, not proof; inspect manually rather than assuming a dependency.

Static indexing covers `.py`, `.ts`, `.tsx`, `.js`, `.jsx`, and `.prisma`. Dynamic dispatch (`getattr`, `eval`, `importlib`, `**kwargs`, `{...props}` spreads, `: any` casts, computed URLs) is surfaced under `blind_spots`.
