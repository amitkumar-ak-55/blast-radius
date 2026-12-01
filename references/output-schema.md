# Output Schema

All tools return deterministic JSON with sorted keys, sorted lists, and POSIX paths relative to `repo_root` (never absolute paths, timestamps, or machine-specific values). Every response includes `truncated` (`bool`).

## Common fields

- `truncated` (`bool`): `true` if results were capped at the limit (default 50).
- `warnings` (`list[str]`, optional): Present only when files were skipped (e.g., syntax error, non-UTF-8, binary, >1 MB, symlink escape) or the cache fell back to in-memory mode.
- `error` (`string`, optional): Present when `repo_root` resolution, path containment (`filepath`, `repo_path`, `scope`), or input validation fails. Empty tool schema fields and `truncated: false` are still preserved.

## `get_symbol_callers`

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
      "file": "auth.py",
      "kind": "function",
      "line": 5,
      "name": "auth.create_user"
    }
  ],
  "grouped_callers": {
    "auth.create_user": [
      {
        "confidence": "direct",
        "definition": "auth.create_user",
        "enclosing_function": "handle_register",
        "file": "routes.py",
        "line": 20,
        "snippet": "    user = create_user(name, email, password)\n    return {"
      }
    ]
  },
  "symbol": "auth.create_user",
  "total_callers": 4,
  "truncated": false
}
```

Note: `enclosing_function` is `null` for module-level references (such as decorators or top-level script calls).

## `get_blast_radius`

```json
{
  "affected": [
    {
      "confidence": "direct",
      "file": "routes.py",
      "function": "handle_register",
      "line": 18
    }
  ],
  "source_definitions": [
    {
      "file": "auth.py",
      "line_end": 11,
      "line_start": 5,
      "name": "create_user",
      "qualified_name": "auth.create_user"
    }
  ],
  "test_files": [
    {
      "confidence": "direct",
      "file": "tests/test_auth.py",
      "references": ["create_user"]
    }
  ],
  "total_affected": 6,
  "truncated": false
}
```

## `get_type_definition`

```json
{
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
  "symbol": "create_user",
  "truncated": false
}
```

## `trace_error`

```json
{
  "callers": [
    {
      "confidence": "direct",
      "definition": "src.components.UserCard.UserCard",
      "enclosing_function": "ProfilePage",
      "file": "src/pages/ProfilePage.tsx",
      "line": 14,
      "snippet": "  return <UserCard user={user} />;"
    }
  ],
  "external_frames": 2,
  "frames": [
    {
      "column": 12,
      "direct_callers": [
        {
          "confidence": "direct",
          "definition": "src.components.UserCard.UserCard",
          "enclosing_function": "ProfilePage",
          "file": "src/pages/ProfilePage.tsx",
          "line": 14,
          "snippet": "  return <UserCard user={user} />;"
        }
      ],
      "enclosing_function": "UserCard",
      "file": "src/components/UserCard.tsx",
      "frame_index": 0,
      "frame_symbol": "UserCard",
      "line": 9,
      "qualified_name": "src.components.UserCard.UserCard"
    }
  ],
  "in_repo_frames": 1,
  "test_files": [
    {
      "confidence": "direct",
      "file": "src/components/UserCard.test.tsx",
      "references": ["UserCard"]
    }
  ],
  "total_callers": 1,
  "total_frames": 3,
  "truncated": false
}
```

Notes:
- External frames (`node_modules`, stdlib, `<anonymous>`, or paths outside `repo_root`) are counted in `external_frames` and never read or exposed as host paths.
- `column` is omitted when the stack frame has no column number (for example, Python tracebacks).

## `get_architecture_view`

Returns read-only structural views derived from the dependency graph (`view` defaults to `"summary"`; valid values: `"summary"`, `"entry_points"`, `"core_modules"`, `"shared_utilities"`, `"critical_paths"`, `"module_boundaries"`, `"circular_dependencies"`, `"layers"`).

### `view="summary"`

```json
{
  "counts": {
    "circular_dependencies": 0,
    "core_modules": 10,
    "critical_paths": 3,
    "entry_points": 4,
    "layer_violations": 0,
    "layers": 3,
    "module_boundaries": 2,
    "shared_utilities": 5
  },
  "scope": "repo",
  "sections": {
    "circular_dependencies": [],
    "core_modules": [],
    "critical_paths": [],
    "entry_points": [],
    "layer_violations": [],
    "layers": [],
    "module_boundaries": [],
    "shared_utilities": []
  },
  "truncated": false,
  "view": "summary"
}
```

### Specific views (`entry_points`, `core_modules`, `shared_utilities`, `critical_paths`, `module_boundaries`, `circular_dependencies`)

```json
{
  "items": [],
  "scope": "repo",
  "total": 0,
  "truncated": false,
  "view": "entry_points"
}
```

### `view="layers"`

```json
{
  "configured": false,
  "layers": [
    {
      "files": ["routes.py"],
      "layer": 2
    }
  ],
  "scope": "repo",
  "total_layers": 1,
  "total_violations": 0,
  "truncated": false,
  "view": "layers",
  "violations": []
}
```

## `get_hidden_contracts`

Returns shared environment/config keys, mutated module-level globals, and matched HTTP/RPC route-client contracts.

```json
{
  "contracts": [
    {
      "confidence": "direct",
      "kind": "shared_env",
      "name": "JWT_SECRET",
      "sites": [
        {
          "file": "auth.py",
          "line": 12,
          "role": "read",
          "symbol": "auth.create_token"
        }
      ]
    }
  ],
  "scope": "repo",
  "total_contracts": 1,
  "truncated": false
}
```

## `assess_change_risk`

Computes an explainable `0–100` risk score (`"low"` `<25`, `"medium"` `25–49`, `"high"` `50–74`, `"critical"` `>=75`) from five deterministic factors alongside full blast-radius and hidden-contract results.

```json
{
  "affected": [
    {
      "confidence": "direct",
      "file": "routes.py",
      "function": "handle_register",
      "line": 18
    }
  ],
  "calibrated": false,
  "factors": [
    {
      "max_points": 35,
      "name": "blast_radius",
      "points": 16,
      "reason": "2 direct callers, 5 total affected symbols"
    },
    {
      "max_points": 15,
      "name": "entry_exposure",
      "points": 5,
      "reason": "crosses package boundary"
    },
    {
      "max_points": 20,
      "name": "hidden_contracts",
      "points": 5,
      "reason": "1 shared state, 0 shared env, 0 API contract(s)"
    },
    {
      "max_points": 10,
      "name": "static_uncertainty",
      "points": 0,
      "reason": "0 name-match-only candidates"
    },
    {
      "max_points": 20,
      "name": "test_coverage",
      "points": 10,
      "reason": "1 affected test file found"
    }
  ],
  "hidden_contracts": [],
  "risk_level": "medium",
  "risk_score": 36,
  "source_definitions": [],
  "test_files": [],
  "total_affected": 5,
  "total_contracts": 0,
  "truncated": false
}
```

## `verify_edit_impact`

Compares predicted blast radius against unified diffs (`diff_text` or read-only `git diff`) and parsed `pytest` / `vitest` / `jest` test outcomes, optionally recording calibration aggregates in `.blastradius/calibration.json`.

```json
{
  "actual_changed_files": ["routes.py"],
  "actual_failed_files": ["tests/test_routes.py"],
  "calibration_recorded": true,
  "file_precision": 1.0,
  "file_recall": 1.0,
  "hit_files": ["routes.py"],
  "missed_diagnostics": [],
  "missed_files": [],
  "missed_test_files": [],
  "passed_predicted_tests": [],
  "predicted_test_hits": ["tests/test_routes.py"],
  "runner": "pytest",
  "target_files": ["auth.py"],
  "test_recall": 1.0,
  "truncated": false,
  "unmodified_predicted_files": []
}
```

## `get_calibration_status`

Returns observed breakage rates per risk factor, hit rates per confidence tier, and suggested calibrated weights (active once `runs_count >= 5`).

```json
{
  "active": false,
  "calibrated_weights": {
    "blast_radius": 35,
    "entry_exposure": 15,
    "hidden_contracts": 20,
    "static_uncertainty": 10,
    "test_coverage": 20
  },
  "confidence_stats": {
    "direct": {"confirmed_hits": 0, "hit_rate": 0.0, "predicted_count": 0},
    "name-match-only": {"confirmed_hits": 0, "hit_rate": 0.0, "predicted_count": 0},
    "via-import": {"confirmed_hits": 0, "hit_rate": 0.0, "predicted_count": 0}
  },
  "default_weights": {
    "blast_radius": 35,
    "entry_exposure": 15,
    "hidden_contracts": 20,
    "static_uncertainty": 10,
    "test_coverage": 20
  },
  "factor_stats": {
    "blast_radius": {"observed_breakage_rate": 0.0, "runs_with_breakage": 0, "triggered_runs": 0},
    "entry_exposure": {"observed_breakage_rate": 0.0, "runs_with_breakage": 0, "triggered_runs": 0},
    "hidden_contracts": {"observed_breakage_rate": 0.0, "runs_with_breakage": 0, "triggered_runs": 0},
    "static_uncertainty": {"observed_breakage_rate": 0.0, "runs_with_breakage": 0, "triggered_runs": 0},
    "test_coverage": {"observed_breakage_rate": 0.0, "runs_with_breakage": 0, "triggered_runs": 0}
  },
  "min_runs_required": 5,
  "runs_count": 0,
  "truncated": false
}
```

## Confidence levels

Results are sorted by confidence (`direct` -> `via-import` -> `name-match-only`), then file path, then line number, **before** truncation:

1. `direct` — resolved directly through imports, local type bindings, or module definitions
2. `via-import` — reachable transitively through downstream calls, inheritance, or import chains
3. `name-match-only` — shares the symbol name (or dotted string path) without static confirmation

## Modified lines format

`get_blast_radius` accepts `modified_lines` as:
- A single integer: `42`
- A list of integers: `[42, 43, 44]`
- A range string: `"42-50"`
