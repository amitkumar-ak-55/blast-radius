# Output Schema

All tools return JSON with a stable schema. Every response includes a `truncated` field (`bool`) and `repo_root` (`string`, POSIX path).

## Common fields

- `truncated` (`bool`): `true` if results were capped at the limit (default 50).
- `repo_root` (`string`): Absolute POSIX path to the resolved repository root.
- `warnings` (`list[str]`, optional): Present only when files were skipped (e.g., syntax error, non-UTF-8, binary) or the cache fell back to in-memory mode.

## `get_symbol_callers`

```json
{
  "symbol": "auth.create_user",
  "ambiguous": false,
  "definitions": [
    {
      "name": "auth.create_user",
      "file": "auth.py",
      "line": 5,
      "kind": "function"
    }
  ],
  "callers": [
    {
      "definition": "auth.create_user",
      "file": "routes.py",
      "line": 20,
      "enclosing_function": "handle_register",
      "snippet": "    user = create_user(name, email, password)\n    return {",
      "confidence": "direct"
    }
  ],
  "grouped_callers": {
    "auth.create_user": [
      {
        "definition": "auth.create_user",
        "file": "routes.py",
        "line": 20,
        "enclosing_function": "handle_register",
        "snippet": "    user = create_user(name, email, password)\n    return {",
        "confidence": "direct"
      }
    ]
  },
  "total_callers": 4,
  "truncated": false,
  "repo_root": "/path/to/repo"
}
```

Note: `enclosing_function` is `null` for module-level references (such as decorators or top-level script calls).

## `get_blast_radius`

```json
{
  "source_definitions": [
    {
      "name": "create_user",
      "qualified_name": "auth.create_user",
      "file": "auth.py",
      "line_start": 5,
      "line_end": 11
    }
  ],
  "affected": [
    {
      "file": "routes.py",
      "function": "handle_register",
      "line": 18,
      "confidence": "direct"
    }
  ],
  "test_files": [
    {
      "file": "tests/test_auth.py",
      "references": ["create_user"],
      "confidence": "direct"
    }
  ],
  "total_affected": 6,
  "truncated": false,
  "repo_root": "/path/to/repo"
}
```

## `get_type_definition`

```json
{
  "symbol": "create_user",
  "definitions": [
    {
      "name": "create_user",
      "qualified_name": "auth.create_user",
      "file": "auth.py",
      "line": 5,
      "kind": "function",
      "signature": "def create_user(name: str, email: str, password: str) -> User",
      "docstring": "Create and save a new user.",
      "decorators": [],
      "parameter_annotations": {
        "name": "str",
        "email": "str",
        "password": "str"
      },
      "return_annotation": "User",
      "base_classes": []
    }
  ],
  "truncated": false,
  "repo_root": "/path/to/repo"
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
