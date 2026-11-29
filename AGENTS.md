# AGENTS.md: BlastRadius

BlastRadius is a local-first agent skill and MCP server that runs on developer machines across Windows, macOS, and Linux. Code, config, and skill instructions must be clean, predictable, portable, and never a nuisance to the user's machine.


## 1. Code quality

- Keep functions small and single-purpose. Return early and keep nesting shallow.
- Do not duplicate logic. Extract a helper or parameterize the difference.
- Use the standard library first (`ast`, `pathlib`, `hashlib`, `json`, `re`, `os`, `tempfile`). For v0.1 the only runtime dependencies are `networkx` and `mcp` (`FastMCP`). Add anything else only with a concrete need, and record why in the PR.
- Target the minimum Python version declared in `pyproject.toml`. Use only language features available in that version.
- Type-annotate public functions, dataclasses, and tool boundaries. Run the type checker in CI.
- Never swallow failures. No bare `except:` and no `except Exception: pass`. Report bad input or unparseable files as structured status or warnings.
- No dead code or speculative features. Items planned for v0.2+ (TypeScript, `trace_error`, architecture views, risk scoring) stay out until scheduled in `plan.md`.
- Docstrings on public APIs should be concise. Comments explain non-obvious invariants, not what the code already says.

## 2. Repository hygiene

- Follow the layout in `plan.md`: package code in `src/blastradius/`, tests in `tests/`, skill docs in `SKILL.md` and `references/`, evals in `evals/`, benchmarks in `benchmarks/`.
- No stray files. Do not leave scratch scripts, debug dumps, `.bak` files, or temporary outputs in the repo root or source tree.
- The repo's `.gitignore` must exclude `.blastradius/`, `__pycache__/`, `.pytest_cache/`, `.mypy_cache/`, `.ruff_cache/`, `.venv/`, `dist/`, `build/`, `*.egg-info/`, and OS files (`.DS_Store`, `Thumbs.db`). Keep it accurate as tooling changes.
- Keep diffs minimal and scoped to the task. Preserve unrelated comments, docstrings, and formatting.
- Performance, token, or accuracy figures may appear in `README.md`, `SKILL.md`, or other docs only if they come from `benchmarks/results/`, and must cite the repo, task count, and run count.
- Use one formatter and one linter, configured in `pyproject.toml`. Do not reformat files you did not otherwise change.

## 3. Cross-platform and zero-nuisance rules

Treat the user's machine and workspace as sacred.

**Paths**
- Use `pathlib.Path` for all filesystem work. Never build paths by string concatenation.
- Store graph keys and JSON output paths as POSIX paths (forward slashes), relative to `repo_root`, so output is identical on every OS.
- Never assume `os.getcwd()` is the target repository. Resolve `repo_root` in this order: the `repo_path` argument; then MCP roots or `BLASTRADIUS_REPO_ROOT`; then the nearest parent containing `.git` or `pyproject.toml`. If none applies, return a structured error. Do not guess.
- Every path a tool receives (`filepath`, `repo_path`) must resolve inside `repo_root` after symlink resolution. Reject anything outside it with a structured error. The server must not read arbitrary files on disk.
- Compare paths case-insensitively only where the filesystem requires it. Do not lowercase stored keys.

**Read-only toward user code**
- Do not modify, format, or touch user source files or git state during indexing or queries. No `git` write commands, ever.
- Write only inside `<repo_root>/.blastradius/`, and give that directory its own `.gitignore` containing `*`.
- Write the cache atomically: write to a temporary file in the same directory, then `os.replace` it into place. Multiple agent sessions can run at once, and a half-written `graph.json` must never be read.
- If the cache cannot be written, index in memory and report a warning. Do not crash.

**Skip junk**
- Always skip `.git`, `.hg`, `.svn`, `.venv`, `venv`, `env`, `node_modules`, `__pycache__`, `.mypy_cache`, `.pytest_cache`, `.ruff_cache`, `.blastradius`, `dist`, `build`, and `*.egg-info`.
- Respect the repo's `.gitignore`. Prefer `git ls-files` when the directory is a git repo and git is available. Otherwise fall back to a documented, tested subset of `.gitignore` rules, and say in the README which subset is supported.
- Guard against symlink loops by not following directory symlinks during the walk. Skip binary files by checking for NUL bytes in the first 8 KB.
- Skip any `.py` file larger than 1 MB and record a warning. Generated code above that size is almost never worth indexing.

**Never crash on messy repositories**
- Real repos contain syntax errors, non-UTF-8 files, unreadable files, and files with a UTF-8 byte order mark.
- Decode files as `utf-8-sig`, which accepts an optional BOM. If decoding fails, skip the file and record a warning. Never use `errors="replace"`, because it silently changes file content.
- Skip unparseable files with a warning and keep indexing the rest.
- Keep line numbers reliable across CRLF and LF line endings. Parse from decoded text with universal newlines, and test both.

**Protect MCP stdio**
- Never write to `stdout` in `src/blastradius/`. No `print()`, no banners. `stdout` belongs to MCP JSON-RPC.
- Configure logging to `stderr` only, at the start of the server entry point.

**Zero hidden footprint**
- No background daemons, no global config changes, no network calls, no telemetry, no package installs at runtime.

**Deterministic output**
- The same repo state must produce byte-identical tool output on every OS. Sort every list and dict key you emit. Do not include timestamps, absolute paths, or machine-specific values in tool results.

## 4. Tool output and SKILL.md

**Tool output**
- Every tool returns a stable schema that includes `truncated: bool`. The default cap is 50.
- Sort by confidence (`direct`, then `via-import`, then `name-match-only`), then by file path, then by line number. Sort before truncating.
- Never drop statically visible matches to shorten a list. Never upgrade a `name-match-only` result to `direct`.
- Schema changes are breaking changes. Update `references/output-schema.md` in the same change.

**SKILL.md**
- Trigger only on multi-file or shared-symbol edits, signature changes, and blast-radius questions. Do not trigger on trivial local edits such as renaming a local variable.
- State the completeness guarantee and confidence levels in plain language. Tell the agent that `name-match-only` results are candidates to verify, not proof.
- Keep the trigger description short and specific. Test it against the trigger evals whenever it changes.

## 5. Verification before finishing

- Write or update fixture and unit tests (`tests/fixtures/mini_repo/` and `tests/test_*.py`) alongside each change.
- Cover these edge cases explicitly: `repo_path` resolution, path containment and symlink escape, Windows and POSIX path normalization, CRLF and LF line endings, UTF-8 BOM files, syntax-error files, ignored directories such as `.venv`, `__init__.py` re-exports, line-range inputs, and truncation order.
- Run the test suite, the linter, the type checker, and `scripts/install_check.py` once it exists. Report only observed results, with the platform each was run on.
- CI must run the test suite on Windows, macOS, and Linux. Cross-platform claims are not verified until it does.