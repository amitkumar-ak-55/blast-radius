# AGENTS.md: BlastRadius

BlastRadius is a local-first agent skill and MCP server that runs on developer machines across Windows, macOS, and Linux. Code, config, and skill instructions must be clean, predictable, portable, and never a nuisance to the user's machine.

Read [plan.md](plan.md) before any architectural or scope change.

## 1. Code quality

- Keep functions small and single-purpose. Return early and keep nesting shallow.
- Do not duplicate logic. Extract a helper or parameterize the difference.
- Use the standard library first (`ast`, `pathlib`, `hashlib`, `json`, `re`), plus `networkx` and `mcp` (`FastMCP`) for v0.1. Add a dependency only when there is a concrete need.
- Type-annotate public functions, dataclasses, and tool boundaries.
- Never swallow failures. No bare `except: pass`. Report bad input or unparseable files as structured status or warnings.
- No dead code or speculative features. Items planned for v0.2+ (TypeScript, `trace_error`, architecture views, risk scoring) stay out until scheduled.
- Docstrings on public APIs should be concise. Comments explain non-obvious invariants, not what the code already says.

## 2. Repository hygiene

- Follow the layout in `plan.md`: package code in `src/blastradius/`, tests in `tests/`, skill docs in `SKILL.md` and `references/`, evals in `evals/`, benchmarks in `benchmarks/`.
- No stray files. Do not leave scratch scripts, debug dumps, `.bak` files, or temporary outputs in the repo root or source tree.
- Never commit `.blastradius/`, `__pycache__/`, `.pytest_cache/`, `.venv/`, build outputs, or OS junk (`.DS_Store`, `Thumbs.db`). Keep `.gitignore` accurate.
- Keep diffs minimal and scoped to the task. Preserve unrelated comments, docstrings, and formatting.
- Performance, token, or accuracy figures may appear in `README.md`, `SKILL.md`, or other docs only if they come from `benchmarks/results/`.

## 3. Cross-platform and zero-nuisance rules

Treat the user's machine and workspace as sacred.

**Paths**
- Use `pathlib.Path` for all filesystem work. Never build paths by string concatenation.
- Store graph keys and JSON output paths as POSIX paths (forward slashes), relative to `repo_root`, so output is identical on every OS.
- Never assume `os.getcwd()` is the target repository. Resolve `repo_root` in this order: the `repo_path` argument; then MCP roots or `BLASTRADIUS_REPO_ROOT`; then the nearest parent containing `.git` or `pyproject.toml`.

**Read-only toward user code**
- Do not modify, format, or touch user source files or git state during indexing or queries.
- Write only inside `<repo_root>/.blastradius/`, and give that directory its own `.gitignore`.
- If the cache cannot be written, index in memory and report a warning. Do not crash.

**Skip junk**
- Always skip `.git`, `.hg`, `.svn`, `.venv`, `venv`, `env`, `node_modules`, `__pycache__`, `.mypy_cache`, `.pytest_cache`, `.ruff_cache`, `.blastradius`, `dist`, `build`, and `*.egg-info`. Respect `.gitignore`.
- Guard against symlink loops, very large non-source files, and binary files.

**Never crash on messy repositories**
- Real repos contain syntax errors, non-UTF-8 files, and unreadable files.
- Decode files as UTF-8. If decoding fails, skip the file and record a warning. Never use `errors="replace"`, because it silently changes file content.
- Skip unparseable files with a warning and keep indexing the rest.

**Protect MCP stdio**
- Never write to `stdout` in `src/blastradius/`. No `print()`, no banners. `stdout` belongs to MCP JSON-RPC. Send diagnostics to `stderr` only.

**Zero hidden footprint**
- No background daemons, no global config changes, no network calls, no telemetry, no package installs at runtime.

## 4. Tool output and SKILL.md

**Tool output**
- Every tool returns a stable schema that includes `truncated: bool`. The default cap is 50.
- Sort by confidence (`direct`, then `via-import`, then `name-match-only`), then by file path, then by line number. Sort before truncating.
- Never drop statically visible matches to shorten a list. Never upgrade a `name-match-only` result to `direct`.

**SKILL.md**
- Trigger only on multi-file or shared-symbol edits, signature changes, and blast-radius questions. Do not trigger on trivial local edits such as renaming a local variable.
- State the completeness guarantee and confidence levels in plain language. Tell the agent that `name-match-only` results are candidates to verify, not proof.

## 5. Verification before finishing

- Write or update fixture and unit tests (`tests/fixtures/mini_repo/` and `tests/test_*.py`) alongside each change.
- Cover these edge cases explicitly: `repo_path` resolution, Windows and POSIX path normalization, syntax-error files, ignored directories such as `.venv`, `__init__.py` re-exports, line-range inputs, and truncation order.
- Run the test suite, plus `scripts/install_check.py` once it exists. Report only observed results.