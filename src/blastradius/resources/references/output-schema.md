# Output Schema

All 5 consolidated MCP tools return deterministic JSON with sorted keys, sorted lists, and POSIX paths relative to `repo_root` (never absolute paths, timestamps, or machine-specific values). Every response includes `truncated` (`bool`).

## Common fields

- `truncated` (`bool`): `true` if results were capped by `cap` (default 50) or `max_tokens` (default 3500). `max_tokens` is applied to the final serialized response after server enrichment, using `ceil(len(json) / 3.8)`.
- `warnings` (`list[str]`, optional): Present when files were skipped (syntax error, non-UTF-8, binary, >1 MB, symlink escape), LKG cache was preserved, or cache fell back to in-memory mode.
- `error` (`string`, optional): Present when `repo_root` resolution, path containment (`filepath`, `repo_path`, `scope`), or input validation fails. Empty tool schema fields and `truncated: false` are still preserved.

## `get_blast_radius`

Replaces `get_blast_radius`, `assess_change_risk`, and `get_hidden_contracts`. Accepts optional `filepath`, `modified_lines` (`int | list[int] | "start-end"`), optional `symbol` (code symbol or HTTP route path such as `"/user/pats"` or `"GET /user/pats"`), `view` (`"summary" | "evidence" | "patch" | "plan"`), `change_type` (`"internal_body" | "signature" | "return_type" | "schema_or_dto" | "jsx_prop" | "rename" | "delete"`), `mutation_kind` (`"additive_compatible" | "breaking_change"`), `max_tokens` (`int`, default `3500`), `calibrated` (`bool`, default `false`), and `repo_path`.

- When `symbol` resolves to multiple definitions or routes, returns `{"ambiguous": true, "candidates": [...], "symbol": "...", "truncated": false}`.
- When `view="plan"` is passed, includes `plan` (`{"edit_order": [{"stage": "backend|barrel_shared|frontend|tests", "files": [...]}], "scan_summary": {"indexed_files": N, "direct": N, "via_import": N, "name_match_only": N, "test_files": N, "blind_spots": N, "snippet_mode": "window|one_line|location", "direct_callers_complete": true, "overflow_omitted_count": N, "coverage_note": "..."}}`), top-level `direct_callers_complete` (`bool`), `overflow_omitted_count` (`int`), and `target` (`{"file": "...", "lines": [...], "symbol": "..."}`). `direct_callers_complete` is `true` whenever every resolved direct static caller site is present in `edit_order` (even if lower-priority `via-import` or `name-match-only` overflow was trimmed into `overflow_omitted_count`), and top-level `truncated` is `true` only when `direct_callers_complete` is `false`. In `output_profile="compact"` with `view="plan"`, `plan` is the sole carrier of call sites (omitting duplicate `sites_by_file`); when `direct + via_import > 0`, `edit_order` retains all `direct` and `via-import` sites losslessly while summarizing `name_match_only` noise in `scan_summary.name_match_only` (capping `edit_order` to at most 5 `name-match-only` samples only when `direct == 0 and via_import == 0`).

```json
{
  "affected": [
    {
      "confidence": "direct",
      "file": "routes.py",
      "function": "handle_register",
      "line": 18,
      "sites": [
        {
          "confidence": "direct",
          "depth": 1,
          "edge_type": "call",
          "line": 20
        },
        {
          "confidence": "direct",
          "depth": 1,
          "edge_type": "call",
          "line": 24
        }
      ],
      "snippet": "    user = create_user(name, email, password)"
    }
  ],
  "blind_spots": [
    {
      "enclosing_symbol": "routes.handle_register",
      "file": "routes.py",
      "kind": "dynamic_attr",
      "line": 24,
      "severity": "high",
      "snippet": "getattr(user, field_name)"
    }
  ],
  "boundary_violations": [
    {
      "client_file": "frontend/components/ClientCard.tsx",
      "import_chain": ["frontend/components/ClientCard.tsx", "frontend/lib/db.ts"],
      "reason": "Client component imports server-only module",
      "server_file": "frontend/lib/db.ts",
      "severity": "high"
    }
  ],
  "calibrated": false,
  "change_type": "signature",
  "co_change_files": [
    {
      "co_occurrences": 4,
      "confidence": 0.85,
      "file": "backend/app/schemas.py",
      "reason": "Historically co-changed with backend/app/auth.py in 4 commits (85% time-decayed confidence)"
    }
  ],
  "contracts": [],
  "edit_scope": {
    "advisory": "Restrict edits to lines 82-101 and top-level imports.",
    "editable_line_span": [82, 101],
    "file": "frontend/src/components/Navbar.tsx",
    "file_total_lines": 342,
    "target_symbol": "components.Navbar.ThemeIconButton"
  },
  "layer_2_modules": [
    {
      "count": 12,
      "edge_types": ["depends_inject"],
      "module": "backend/app/routers",
      "sample_symbols": ["backend.app.routers.admin.list_users"]
    }
  ],
  "mutation_kind": "breaking_change",
  "omitted_direct_sites": 0,
  "risk_factors": [],
  "risk_level": "medium",
  "risk_score": 36,
  "source_definitions": [],
  "stale_files": [],
  "test_files": [
    {
      "confidence": "direct",
      "file": "tests/test_auth.py",
      "references": ["create_user"],
      "source": "static_graph"
    }
  ],
  "total_affected": 6,
  "total_contracts": 0,
  "truncated": false
}
```

Note: `edit_scope` and `migration_advisory` are included only when applicable (single targeted symbol inside a larger file `> symbol_loc + 20`, and breaking changes affecting `> 15` files respectively). `stale_files` lists any files currently holding a syntax error whose previous valid facts were preserved via LKG cache. `co_change_files` lists advisory code files (`>= 3` commits and `>= 0.55` time-decayed confidence, excluding bulk commits >25 files) not already linked in `affected`. `test_files[].source` is `"static_graph"`, `"runtime_coverage"`, or `"static_graph+runtime_coverage"`.

`affected[].line` keeps its established meaning: the start line of the affected declaration in its own file. Exact Layer-1 reference sites are reported separately in `affected[].sites`. Each site contains `confidence`, `depth`, `edge_type`, and `line`, plus `file` when the site is not in `affected[].file`. Sites are deduplicated by `(file, line)` and sorted by confidence (`direct`, then `via-import`, then `name-match-only`), then file, then line. A Layer-1 caller can therefore show two sites on lines 3 and 4 while `affected[].line` still points at the declaration on line 2.

`omitted_direct_sites` (`int`) counts statically confirmed Layer-1 sites (`direct` or `via-import`) that were dropped by `cap` or `max_tokens`. `name-match-only` candidates are advisory and are not counted as omitted direct sites. `layer_2_modules` only aggregates overflow at depth `>= 2`; omitted Layer-1 entries and their sites are never mixed into it.

Final token budgeting is strict: `max_tokens` is checked against the response after all server enrichment. Trimming removes optional arrays and risk factors first, then snippets, then site lists (folding their confirmed counts into `omitted_direct_sites`), then affected entries from the end. When even that cannot fit, the response collapses to a bounded minimum envelope containing `affected: []`, `change_type`, `mutation_kind`, `layer_2_modules: []`, `omitted_direct_sites`, `risk_level`, `risk_score`, `risk_status`, `total_affected`, `total_contracts`, and `truncated: true`. Budgets smaller than the minimum envelope still receive that envelope as a documented floor; for example, `max_tokens=150` always returns a valid bounded response.

Compact blast responses retain nonempty safety categories under truncation. When details exceed the requested budget, `omitted_by_category` maps each summarized category to its exact omitted count. The minimum envelope retains the total affected, empty site map, truncation and omission counts, and the core recovery hint when applicable. A request smaller than that envelope receives the envelope.

On validation or analysis failure, `error` is set and risk is explicitly unavailable: `"risk_status": "unavailable"`, `"risk_level": null`, and `"risk_score": null`. A failed query is never reported as `"risk_level": "low"` with `"risk_score": 0`.

### `contracts[].kind` values

- `shared_env` — two or more non-test files read/write the same environment key.
- `shared_state` — two or more functions read/mutate the same module global.
- `api_contract` — an HTTP client endpoint matches a backend server route (same path/method), or a Client Component invokes a `"use server"` Server Action. Server Action contracts use `method="RPC"` and `path="server_action://<action_file>#<action_name>"`; they surface only when the caller and action live in different files.
- `db_table` — two or more distinct non-test files touch the same canonical database table. Roles: `def:sqlalchemy`, `def:prisma`, `def:drizzle` (schema producers) and `ref:query`, `ref:migration`, `ref:raw_sql` (schema consumers). Table names are normalized case-insensitively with quotes stripped while preserving explicit `schema.table` qualifiers so `public.users` and `audit.users` do not collide; `public.users` matches `public.users` directly, and unqualified `users` matches a single unambiguous or unqualified table as `name-match-only`. Confidence is `direct` when a reference resolves to a registered table definition, otherwise `name-match-only`.

`db_contract` is a directional traversal edge (consumer -> table hub -> producer) and never produces symmetric query <-> query fan-out; virtual `TABLE:*` hub nodes are excluded from user-visible `affected` output.

`server_action` is a directional traversal edge from a form `action`, `formAction`, `useActionState` / `useFormState` binding, direct `await action(...)`, or `startTransition` call to a registered `"use server"` action. It is emitted only when the target is a module-level or inline Server Action definition; ordinary functions and components never receive this edge.

`boundary_violations` flags illegal Client Component imports of server-only modules (`server-only`, `next/headers`, `fs`, `prisma`, `drizzle-orm`, etc.) and files that mix `"use client"` with top-level or inline `"use server"`. Importing a legal `"use server"` action module from a Client Component is not a violation, and traversal stops at that action boundary.

## `get_symbol_context`

Replaces `get_symbol_callers` and `get_type_definition`. Accepts `symbol`, `scope` (`"repo"` or relative POSIX path), `include_body` (`bool`, default `false`), and `repo_path`.

```json
{
  "ambiguous": false,
  "callers": [
    {
      "confidence": "direct",
      "definition": "auth.create_user",
      "enclosing_function": "handle_register",
      "file": "routes.py",
      "line": 20,
      "snippet": "    user = create_user(name, email, password)\n    return {"
    }
  ],
  "definitions": [
    {
      "base_classes": [],
      "decorators": [],
      "docstring": "Create and save a new user.",
      "file": "auth.py",
      "kind": "function",
      "line": 5,
      "name": "create_user",
      "parameter_annotations": {
        "email": "str",
        "name": "str",
        "password": "str"
      },
      "qualified_name": "auth.create_user",
      "return_annotation": "User",
      "signature": "def create_user(name: str, email: str, password: str) -> User"
    }
  ],
  "grouped_callers": {},
  "symbol": "create_user",
  "total_callers": 4,
  "truncated": false
}
```

Definitions include `pydantic_fields` / `from_attributes` for Pydantic `BaseModel` subclasses, `structured_fields` / `structured_kind` for `@dataclass` / `TypedDict` / `NamedTuple` types, `jsx_props` / `jsx_props_type` for typed React components, and `body` when `include_body=true`.

When two or more declarations share a display name (for example `pkg.py` and `pkg/__init__.py` both declaring `pkg.work`, or a `.d.ts` declaration beside its `.ts` implementation), `ambiguous` is `true` and `definitions` lists every declaration with its own `file`. Caller groups then use the lossless file-qualified key `file::qualified_name`, such as `pkg.py::pkg.work` and `pkg/__init__.py::pkg.work`. Unique symbols keep their established bare qualified names, such as `auth.create_user`. `scope` continues to filter caller files only; it does not select one definition.

## `verify_edit_impact`

Compares predicted blast radius against unified diffs (`diff_text` or read-only `git diff`), checks diff containment against `edit_scope`, reconciles AST-derived `change_type` against the pre-edit snapshot (or `HEAD` fallback), runs optional `basedpyright`/`pyright`/`tsc` diagnostics (`run_typecheck=true`), parses `pytest`/`vitest`/`jest` test output, and optionally records calibration in `.blastradius/calibration.json`.

Verification prefers the uncapped prediction saved by `get_blast_radius` in the same worktree and server session. Baselines are keyed by target file, edited lines/symbols, and source hash, so two queries targeting different symbols in one file are preserved separately. `target_files` lists the queried target; `actual_changed_files` lists every observed non-test diff file, including the target. `file_precision`, `file_recall`, and `test_recall` are `null` when there is no valid denominator or no usable baseline.

```json
{
  "actual_changed_files": ["routes.py"],
  "actual_failed_files": ["tests/test_routes.py"],
  "ast_change_classifications": [
    {
      "actual_change": "signature_changed",
      "file": "auth.py",
      "mismatch": false,
      "source_basis": "pre_edit_snapshot"
    }
  ],
  "baseline_status": "available",
  "boundary_violations": [],
  "calibration_recorded": true,
  "change_type_mismatch_warnings": [],
  "diff_containment_warnings": [],
  "file_precision": 1.0,
  "file_recall": 1.0,
  "hit_files": ["routes.py"],
  "missed_diagnostics": [],
  "missed_files": [],
  "missed_test_files": [],
  "passed_predicted_tests": [],
  "predicted_test_hits": ["tests/test_routes.py"],
  "reconciled_affected_files": [],
  "runner": "pytest",
  "stale_files": [],
  "target_files": ["auth.py"],
  "test_recall": 1.0,
  "truncated": false,
  "typecheck_checked_scope": [
    {"exit_code": 0, "paths": ["auth.py", "routes.py"], "status": "passed", "tool": "pyright"}
  ],
  "typecheck_diagnostics": [],
  "typecheck_notes": [],
  "typecheck_outside_prediction_errors": {"count": 0, "sample": []},
  "typecheck_skipped_scope": [],
  "typecheck_status": "passed",
  "unmodified_predicted_files": []
}
```

`baseline_status` is one of:

- `available` — one pre-edit baseline matched the edit intent. File and test metrics are computed from its uncapped predicted sites and merged static + runtime-coverage test files.
- `ambiguous` — multiple plausible baselines matched and no explicit target disambiguated them. `file_precision`, `file_recall`, and `test_recall` are `null`.
- `unavailable` — no valid pre-edit baseline or identifiable target exists. `actual_changed_files`, diff containment, and typecheck results are still returned; `file_precision`, `file_recall`, and `test_recall` are `null`. The verifier never fabricates `0.0` or `1.0` for a missing baseline.

The verifier assigns `typecheck_status` before filtering diagnostics for display.

- `failed` means at least one checker timed out, crashed, returned malformed output or an
  unclassified nonzero exit, or reported a config failure. An applicable TypeScript file with
  no enclosing `tsconfig.json` also counts as a config failure. See `typecheck_notes` and
  `warnings`.
- `errors_found` means a checker reported type errors anywhere in its checked scope and no
  check failed. Errors can predate the edit.
- `skipped` means no applicable check ran, or some required scope was skipped and every check
  that ran was clean. This includes unavailable binaries, disabled checks, and project limits.
- `passed` means every applicable check completed with a clean, zero-error exit.

`typecheck_checked_scope` lists each attempted checker with its `tool`, repository-relative
`paths`, per-check `status`, and `exit_code` (`null` when unavailable). Paths are the exact
Python file arguments or the TypeScript project config passed to the checker. TypeScript
project membership follows that config. The verifier checks up to three nearest distinct TS
projects in path order. `typecheck_skipped_scope` lists the `language`, `paths`, and `reason`
for applicable files or projects that were skipped.

`typecheck_diagnostics` lists diagnostics in predicted or edited files. The separate
`typecheck_outside_prediction_errors` object counts all error occurrences outside that set and
samples up to five (or the result cap, if lower). Each sample includes `file`, `line`, `code`,
`message`, `severity`, and `tool`. Global or out-of-repository locations may have a null
`file` or `line`. An empty `code` means the checker provided no diagnostic rule.

## `trace_error`

Parses pasted Python, V8/Node/React, or Firefox stack traces into contained repository frames, enclosing definitions, callers, and affected test files.

```json
{
  "callers": [],
  "external_frames": 2,
  "frames": [],
  "in_repo_frames": 1,
  "test_files": [],
  "total_callers": 1,
  "total_frames": 3,
  "truncated": false
}
```

## `get_architecture_view`

Replaces `get_architecture_view` and `get_calibration_status`. Valid `view` values: `"summary"`, `"entry_points"`, `"core_modules"`, `"shared_utilities"`, `"critical_paths"`, `"module_boundaries"`, `"circular_dependencies"`, `"layers"`, `"calibration"`.

### `view="calibration"`

Returns observed breakage calibration statistics and adjusted factor weights from `.blastradius/calibration.json` alongside `scope` and `view: "calibration"`.

## Confidence levels

Results are sorted by confidence (`direct` -> `via-import` -> `name-match-only`), then file path, then line number, **before** truncation:

1. `direct` — confirmed through static import, local type binding, FastAPI DI, JSX prop, Server Action binding, or HTTP/RPC contract
2. `via-import` — reachable transitively through downstream calls, inheritance, barrel re-exports, or test mocks
3. `name-match-only` — shares the symbol name or dotted string path without static confirmation

## Tool & Output Profiles

### Tool profiles (`--profile full|core`)

- `full` (default): Registers all 5 tools (`get_blast_radius`, `get_symbol_context`, `verify_edit_impact`, `trace_error`, `get_architecture_view`).
- `core`: Registers only `get_blast_radius` and `verify_edit_impact`. When `get_blast_radius` truncates under `core`, it adds `recovery_hint` advising per-file / narrower line-range re-queries (and `layer_2_modules` inspection) instead of falling back to `get_symbol_context`.

### Output profiles (`--output-profile full|compact`)

- `full` (default): Emits the full nested schema shown above (`affected`, `callers`, `typecheck_skipped_scope`, etc.).
- `compact`: Returns compact JSON (`structured_output=False` when supported by the MCP SDK) with exact file-grouped entries:
  - `get_blast_radius`: select `view` per MCP call (or the server startup default). All views retain locations (`sites_by_file`), confidence, counts, tests, contracts, safety fields, truncation and omitted counts, subject to the token budget. `risk_heuristic: true` labels risk metadata without implying a predictive guarantee.
    - `summary` (default): minimal file-grouped locations (`{"conf", "line"}`), counts, and safety fields; omits occurrence spans, `symbol`/`kind` metadata, `source`, `next_action` prose, duplicate groups, `windows_by_file`, and numeric risk prose.
    - `evidence`: declaration/consumer proof and observed AST-shape `groups` with irregular `exceptions`; numeric risk is under `risk` with `heuristic: true`.
    - `patch`: deduplicated shortest-unique adaptive `windows_by_file`, occurrence spans and `windows_omitted`. `col_encoding: "utf8_bytes"` describes `start`/`end` offsets; `anchor_unique: false` and `anchor_omitted_reason` explain ambiguous anchors.
    - Invalid `view` values return a structured error. Full output accepts valid views without changing its schema.
  - `get_symbol_context`: `callers_by_file`, `definitions` (empty/false fields and `docstring` omitted), `symbol`, `total_callers`, optional `ambiguous`, `truncated`, `warnings`.
  - `verify_edit_impact`: `baseline_status`, `typecheck_status`, `skipped_by_reason` (grouped skip reasons -> sorted unique paths), plus non-empty verification metrics and diagnostics.

### Contract counterexamples (`contract_checks`, `verify_edit_impact` & `blastradius check`)

- `overall_status`: `"confirmed_break" | "indeterminate" | "compatible" | "not_applicable"` (`confirmed_break` if any finding broke; `indeterminate` if any scope/binding is unknown with zero breaks; `compatible` when one or more checks passed and no unknowns remain, otherwise `not_applicable`).
- `checked_scope_count` (`int`): Number of findings evaluated with statically clear bindings/ownership.
- `unknown_scope_count` (`int`): Number of abstained (`"indeterminate"`) findings or unresolved scopes.
- `findings` (`list[dict]`): Deterministic list of `{evidence, file, kind, line, reason, status}`, where `kind` includes `"http_contract"`, `"python_signature"`, `"ts_function_signature"`, `"jsx_props"`, and `"unused_prop_observation"` (for untyped `.jsx` props no longer read in the component body, never emitted as `"confirmed_break"`). In `blastradius check --json`, `indeterminate` rows are omitted from `findings` by default (pass `--include-indeterminate` to emit them), and top-level `indeterminate_count` (`int`) + `omitted_indeterminate_count` (`int`) record the exact counts.

- `applicable` (`bool`): false when no applicable checks ran and no unknown scope remains (`checked_scope_count == 0`, `unknown_scope_count == 0`, status `not_applicable`). `compatible` requires at least one supported check to pass with no breaks or unknowns.
- `checks_summary`: independent statuses for `diff_containment`, `contract_checks`, `typecheck`, `tests`, and `change_classification`: `passed`, `failed`, `skipped`, `indeterminate`, or `not_applicable`. A skipped or inapplicable dimension is never counted as passed. CLI contract-only checks mark the other dimensions skipped.
