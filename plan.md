# BlastRadius: Project Plan (v2.2)

BlastRadius is an installable agent skill backed by a local MCP server. Before a coding agent edits code, it asks BlastRadius what depends on that code, and gets back the files, call sites, and tests that must be checked. The agent then makes the change with that list in hand.

Published as an open-source GitHub repository ([`amitkumar-ak-55/blast-radius`](https://github.com/amitkumar-ak-55/blast-radius), distribution name `blastradius-skill`) that developers install the way they install other agent skills and MCP servers.

---

## Current Status Snapshot

- **Current version:** `0.3.0` on `main` (`v0.1.0` and `v0.2.0` tagged and released on GitHub)
- **Completed:** `v0.1.0` (Python AST indexing + 3 core tools), `v0.2.0` (`tree-sitter` TypeScript/TSX/JS/JSX parser, `tsconfig.json` `baseUrl` + `paths` & barrel `index.ts` resolution, `trace_error` MCP tool, and pinned 8-task TypeScript OSS benchmark), and **`v0.3.0` Architecture Views** (`get_architecture_view` tool covering entry points, core modules, shared utilities, critical paths, module boundaries, circular dependencies, and inferred/configured architectural layers)
- **Verified locally (`win32`, Python `3.14.5`):** `pytest` (`57 passed, 3 skipped`), `ruff check`, `mypy src` (`10` source files), `evals/run_evals.py` (`6/6` task evals, `12+12` trigger cases), and `scripts/install_check.py --stdio`
- **Verified in GitHub Actions CI:** 6/6 matrix jobs passed on `f9ae19f` and `6669298` (`ubuntu-latest`, `macos-latest`, `windows-latest` × Python `3.10`, `3.13`); re-verifying on the `v0.3.0` push
- **Next feature milestone (post-v0.3.0):** **v0.4** — Pillar 2 prediction (hidden contracts and explainable risk scoring)

---

## Goal

Give coding agents the habit that senior engineers already have: before changing code, find everything the change touches, and know which tests verify it.

Experienced engineers don't remember every dependency. They use "find usages" in their IDE, rely on type checkers and tests to catch what they miss, and get a second pair of eyes through code review. Agents don't have an IDE. They have grep and file reads, which is slow, expensive in tokens, and easy to get wrong. BlastRadius provides the equivalent of "find usages" plus "which tests to run" as a tool the agent can call before it edits.

BlastRadius does not replace the IDE, the test suite, or code review. It makes the agent's first step as thorough as a careful senior engineer's.

---

## 1. Problem

Coding agents edit a function or class without seeing what depends on it. Changing a signature in `auth.py` can break several API controllers, background workers, and frontend types. The agent finds the breakage only after running tests, one round trip at a time. Along the way it often reads large amounts of unrelated code through grep, which fills the context window and costs tokens.

Two everyday cases show the same problem:

- **Editing a shared piece of code.** A developer pastes a browser error and the whole component into the agent. The agent needs the stack frames and their callers, not the whole file.
- **Exploring an unfamiliar repo.** Someone skimming a cloned repo finds an API they don't know. The question they care about is what else changes if this changes, and the answer should come without reading many files.

BlastRadius is built to answer that question at edit time.

---

## 2. Principles

- **One question, answered well.** BlastRadius answers "if this changes, what else must change?" It does not explain code to a reader. Explanation tools are out of scope for the whole project.
- **Completeness over brevity.** For a given symbol, the tool returns every dependent it can statically find, including low-confidence matches. It never silently drops a result to shorten the list.
- **Honest guarantees.** Static analysis cannot see dynamic dispatch, string-based lookups, or reflection. The guarantee is that nothing statically visible is missing, not that nothing can break. The skill and the README both say this in plain terms.
- **The agent decides.** BlastRadius gives the agent a complete starting list with confidence labels. The agent applies its own judgment about what to change.
- **Local by default.** Code never leaves the user's machine. No hosted service in the project's initial versions.
- **Measure before claiming.** Every performance or effectiveness number published comes from a committed, reproducible benchmark in `benchmarks/results/`.

---

## 3. Full scope (long-term)

The full project has three pillars, plus supporting architecture views and language coverage.

**Pillar 1: Know before you edit.** Given a symbol or a changed line, return every place it is used, with confidence labels. Covers Python (`v0.1`) and TypeScript/TSX (`v0.2`).

**Pillar 2: Predict what will break.** Go beyond direct callers to hidden contracts, behavioral dependencies, and an explainable risk score (`v0.4`).

**Pillar 3: Verify what actually broke.** After an edit, compare predicted impact against real test results and modified files to improve future predictions (`v0.5`).

**Architecture views (`v0.3`)** derived from the same graph:
- Entry points (nodes with no inbound calls, or route decorators)
- Core modules (ranked by how many modules depend on them)
- Shared utilities (high fan-in functions)
- Critical paths (paths connecting public entry points to high fan-in data/auth layers)
- Module boundaries (edges that cross package or directory lines)
- Circular dependencies (strongly connected components in the import graph)
- Architectural layers (inferred from import direction, with optional user configuration)

**Frontend stack traces (`v0.2`)** via `trace_error`: maps a pasted stack trace to file and line, returns the enclosing function, and lists its direct callers and affected test files.

**Languages:** Python (`v0.1`) and TypeScript / TSX (`v0.2`).

---

## 4. Initial scope (v0.1)

v0.1 is deliberately narrow. It proves Pillar 1 on Python and ships as a usable skill + MCP bundle.

**In scope:**
- [x] **Language:** Python only (`ast`-based static indexing).
- [x] **Tools:**
  - `get_symbol_callers(symbol_name, scope="repo", repo_path=None)`: call sites with file, line, enclosing function, and a 2-line snippet. Accepts `module.Class.method`, `Class.method`, or bare name. Ambiguous bare names return `ambiguous: true` and matches grouped under `grouped_callers`.
  - `get_blast_radius(filepath, modified_lines, repo_path=None)`: maps planned or modified lines (`42`, `[42, 43]`, or `"42-50"`) to innermost enclosing definitions (including decorator lines), walks reverse call, import, inheritance, and type-reference edges transitively, and returns downstream functions, affected files, and test files.
  - `get_type_definition(symbol, repo_path=None)`: signature, first docstring line, decorators, parameter/return annotations, and base classes without the body.
- [x] **Confidence tags:** `direct`, `via-import`, `name-match-only`.
- [x] **Output contract:** deterministic canonical JSON on every tool, `truncated: bool` (default cap `50`), sorted by confidence (`direct` -> `via-import` -> `name-match-only`), then file path, then line number *before* truncation, with relative POSIX paths only and structured `error` / `warnings` fields.
- [x] **Graph & cache:** per-file AST facts cached atomically (`os.replace`) under `<repo_root>/.blastradius/cache.json` keyed by SHA-256 content hash (with `.blastradius/.gitignore` containing `*`), plus in-memory resolved `NetworkX` graphs keyed by `repo_root` and read-only fallback.
- [x] **Server & distribution:** local FastMCP server over stdio (`blastradius-skill` / `blastradius` scripts in `pyproject.toml`), drop-in `.mcp.json`, and `scripts/install_check.py --stdio`.
- [x] **Skill & references:** `SKILL.md`, `references/output-schema.md`, and `references/limitations.md`.
- [x] **Evals:** `10` positive + `10` negative trigger evals (`evals/trigger-evals/cases.json`), `5` task evals on the fixture repo, and `evals/run_evals.py`.
- [x] **Benchmark:** `18` edit tasks across `3` pinned Python repos (`pallets/itsdangerous`, `pytest-dev/pluggy`, `pallets/click`), `--mode static` (`n = 3` runs/task) committed to `benchmarks/results/static_eval.json`, plus `--mode agent` A/B harness in `benchmarks/run.py`.
- [ ] **Publishing & verification:** confirm cross-platform GitHub Actions CI green, run `--mode agent` benchmark when quota permits, verify clean `uvx`/wheel install, tag `v0.1.0`, and publish GitHub release.

**Out of scope for v0.1 (enforced by `AGENTS.md` until scheduled):**
- TypeScript and TSX (scheduled for `v0.2`)
- `trace_error` (scheduled for `v0.2`)
- Architecture views (scheduled for `v0.3`)
- Risk scoring and hidden-contract prediction (scheduled for `v0.4`)
- Verification against actual breakage (scheduled for `v0.5`)
- Explanation tools
- IDE integration
- Any hosted service
- Speed or token claims not backed by `benchmarks/results/`

**Definition of done for v0.1:**
- [x] Point BlastRadius at a Python repo and get a complete caller list and blast radius with honest confidence labels and deterministic schemas.
- [x] Reproducible static benchmark committed under `benchmarks/results/static_eval.json` and documented in `README.md`.
- [ ] A stranger can install the skill and MCP server in under five minutes on Linux, macOS, or Windows (verified by CI + clean-room install check) and run against `v0.1.0`.

---

## 5. Roadmap

- **v0.1 (Python — Core complete, release gate open):** the three tools, `SKILL.md` + FastMCP stdio server, fixture repo, `AGENTS.md` hardening, cross-platform CI matrix, static benchmark, and honest `README.md`.
- **v0.2 (TypeScript / TSX and `trace_error`):** TypeScript, TSX, JS, JSX parsing via `tree-sitter`, ES/TS module + `tsconfig.json` path resolution, and `trace_error` mapping pasted browser/Node/Python stack frames to enclosing definitions, direct callers, and tests.
- **v0.3 (Architecture views):** read-only structural query tool(s) for entry points, core modules, shared utilities, module boundaries, circular dependencies, and architectural layers derived from the existing graph.
- **v0.4 (Prediction — Pillar 2):** hidden contracts, behavioral/config coupling signals, and explainable numeric/factor risk scoring.
- **v0.5 (Verification — Pillar 3):** post-edit diff + pytest/vitest result comparison against predicted blast radius, logging precision/recall feedback to calibrate future predictions.

Versions after v0.1 are sequenced by evidence: each version starts only after the previous version's release gate and user-feedback exit criteria are satisfied.

---

## 6. Design

### 6.1 Prior art

Graphify builds a graph-based index of a whole codebase aimed at architecture navigation and explaining how a system fits together. BlastRadius answers a narrower, edit-time question: given planned lines or a symbol, what callers break and which tests must run, with explicit confidence labels and pre-truncation sorting. Other symbol-navigation and impact MCP servers (`blastradius-mcp` for cross-repo infra memory, `vk0dev/code-impact-mcp`) address different niches; the README states BlastRadius's distinction directly.

### 6.2 Parsing and graph build

For v0.1, Python's `ast` module is used. Each file produces nodes for modules, classes, functions, and methods, each with POSIX relative file path and line range (including decorator lines so edits on `@decorator` lines still map to the decorated definition). Edges cover:
- definition containment
- imports (including `__init__.py` and `import *` re-exports, plus `src/` layout detection)
- calls (`self.method()` and `super().method()` resolved within the class/MRO hierarchy when statically visible; arbitrary `obj.method()` and dotted string refs such as `mock.patch("...")` emitted as `name-match-only` candidates grouped by candidate definition rather than dropped; `@overload` declarations deduplicated in favor of implementations)
- inheritance, decorators, and type annotations

Each edge carries a confidence label (`direct`, `via-import`, `name-match-only`). `tree-sitter` + `tree-sitter-typescript` are scheduled for `v0.2`.

### 6.3 Storage, caching, and repository hygiene

Parsed per-file AST facts (definitions, imports, raw call sites, type/decorator/string refs, line ranges) are cached under `<repo_root>/.blastradius/cache.json` keyed by each file's SHA-256 content hash, with `<repo_root>/.blastradius/.gitignore` containing `*`.

Cache and discovery invariants:
1. Prefer `git ls-files --cached --others --exclude-standard` when in a git repo with `git` installed; otherwise walk without following directory symlinks and apply a documented subset of `.gitignore`.
2. Always skip ignored directories (`.git`, `.hg`, `.svn`, `.venv`, `venv`, `env`, `node_modules`, `__pycache__`, `.mypy_cache`, `.pytest_cache`, `.ruff_cache`, `.blastradius`, `dist`, `build`, `*.egg-info`), symlinks escaping `repo_root`, binary files (NUL bytes in first 8 KB), and Python files `> 1 MB` (recording warnings).
3. Decode with `utf-8-sig` (preserving BOM compatibility without `errors="replace"`) and normalize CRLF/LF line endings consistently.
4. On query, compare SHA-256 file hashes against `cache.json`, re-parse only modified files, drop deleted files, and re-resolve cross-file edges in memory.
5. Write `cache.json` atomically via temp file in `.blastradius/` + `os.replace`; fall back to in-memory indexing with a warning if the repo is read-only.

### 6.4 Query layer

- Name-to-node lookup (`module.Class.method`, `Class.method`, bare name) and `NetworkX` directed graph + reverse adjacency lookup.
- `get_blast_radius` accepts `int`, `list[int]`, or `"start-end"` line ranges, maps lines to innermost enclosing definitions (including decorator ranges), runs reverse BFS over call, import, inheritance, and type-reference edges, collects affected test files, sorts deterministically (`direct` -> `via-import` -> `name-match-only`, then path and line), and caps at `50` items (`truncated: bool`).
- `v0.2` adds `trace_error` stack-frame parsing + mapping onto the same query layer.

### 6.5 Runtime: local MCP server

BlastRadius runs as a local MCP server over stdio (`FastMCP`), logging only to `stderr` and never writing to `stdout`.

`repo_root` resolution priority:
1. Explicit `repo_path` argument on the tool call
2. MCP client `roots` or `BLASTRADIUS_REPO_ROOT` environment variable
3. Nearest parent containing `.git` or `pyproject.toml` walking upward from target `filepath` or `cwd`

Every `repo_path`, `filepath`, and `scope` argument must resolve inside `repo_root` after symlink resolution; anything outside returns a structured error schema (`error: str`, `truncated: false`).

### 6.6 Agent adoption and installation

- **Zero-friction install:** `pyproject.toml` publishes `blastradius-skill` and `blastradius` console/uvx entry points, `.mcp.json` wires `uvx`, and `scripts/install_check.py --stdio` validates an end-to-end JSON-RPC handshake (`initialize`, `tools/list`, `tools/call`).
- **Behavioral rules in `SKILL.md`:** instructs agents when to invoke BlastRadius (shared symbols, signature edits, multi-file refactors), when to skip it (trivial local variable renames), how to read `confidence` tags and `name-match-only`, and states the static completeness boundary.

### 6.7 Repository layout (current + planned v0.2 extensions)

```text
blastradius/
├── .github/workflows/ci.yml  # Linux/macOS/Windows × Python 3.10/3.13 CI
├── .mcp.json                 # drop-in uvx MCP client configuration
├── AGENTS.md                 # engineering, cross-platform, and verification rules
├── LICENSE                   # MIT
├── README.md                 # limitations, Graphify diff, quickstart, static benchmarks
├── SKILL.md                  # agent trigger rules, confidence tags, completeness note
├── plan.md                   # this project plan
├── pyproject.toml            # blastradius-skill package, ruff, mypy, pytest config
├── src/blastradius/
│   ├── __init__.py
│   ├── server.py             # FastMCP stdio server, repo_root resolution, path containment
│   ├── indexer.py            # shared repo walk/git ls-files, Python ast facts, file guards
│   ├── ts_parser.py          # tree-sitter TypeScript/TSX/JS/JSX parser
│   ├── resolver.py           # Python + TS/JS imports, tsconfig paths, inheritance, MRO
│   ├── graph.py              # NetworkX directed graph + reverse lookups
│   ├── blast.py              # line-range mapping, reverse BFS, deterministic sort & cap
│   ├── trace_error.py        # browser/Node/Python stack frame parser & caller mapper
│   └── cache.py              # atomic SHA-256 cache under .blastradius/cache.json
├── references/
│   ├── limitations.md        # static AST limitations & completeness guarantee
│   └── output-schema.md      # deterministic JSON schema for every tool
├── scripts/
│   └── install_check.py      # install, stdout-silence, and --stdio MCP smoke verifier
├── tests/
│   ├── fixtures/
│   │   ├── mini_repo/        # 12-file Python fixture repo
│   │   └── expected_outputs.json
│   └── test_*.py             # fixture exact-match, indexer/resolver, server/security, evals, benchmarks
├── evals/
│   ├── run_evals.py          # executes all task eval graders & validates trigger cases
│   ├── trigger-evals/cases.json  # 10 positive + 10 negative near-miss prompts
│   └── <case-name>/          # 5 task evals (prompt.md, case.yaml, graders/grade.py)
└── benchmarks/
    ├── repos.json            # 3 pinned Python repos (itsdangerous, pluggy, click)
    ├── tasks/tasks.json      # 18 realistic refactoring tasks with test commands
    ├── run.py                # --mode static and --mode agent A/B harness
    └── results/
        └── static_eval.json  # committed static benchmark baseline (18 tasks, n=3)
```

---

## 7. Evaluation

- [x] **Trigger evals (`evals/trigger-evals/cases.json`):** `10` positive prompts and `10` negative near-misses validated by `evals/run_evals.py` and `tests/test_evals.py`.
- [x] **Task evals (`evals/*/graders/grade.py`):** `5` automated task eval cases on `tests/fixtures/mini_repo/` checking exact caller lists, confidence order before truncation, decorator edits, and signature/contract queries (`5/5` passing).
- [x] **Static benchmark (`benchmarks/results/static_eval.json`):** `18` edit tasks (`6` each across `itsdangerous`, `pluggy`, `click`, `n = 3` runs/task) — median caller-file recall `1.000`, median confirmed precision `1.000`, median test-file recall `1.000` (`17/18` at `1.000`), median cold query `454.3 ms`, median warm query `238.8 ms`.
- [ ] **Live agent A/B benchmark (`benchmarks/run.py --mode agent`):** run all `18` tasks × `3` runs per condition (`without_tools` vs `with_tools`) once API/Codex quota is available, measuring turns, tokens, wall time, false-positive impact, and test pass rate.

---

## 8. Claims policy

- Only publish numbers that come from committed files in `benchmarks/results/`.
- Each published number states the repo, the task count, the run count, and the condition.
- Never publish unmeasured turn, token, or speed claims; report live agent A/B deltas only after `--mode agent` results are committed.
- Known limitations appear near the top of `README.md`, not at the bottom.
- The completeness statement reads: *"BlastRadius lists everything statically visible in the repo. It cannot see dynamic calls, string-based lookups, or reflection."*

---

## 9. Build phases

### v0.1 Phases

#### Phase 0: Setup and fixture — COMPLETED (`b087c48`)
- [x] Choose distinct package name (`blastradius-skill`), initialize MIT repo (`amitkumar-ak-55/blast-radius`), `pyproject.toml`, `.mcp.json`, `.gitignore`, and `SKILL.md`.
- [x] Build 12-file `tests/fixtures/mini_repo/` fixture (including `__init__.py` re-exports, class hierarchy, decorators, workers, routes, CLI, tests) and `tests/fixtures/expected_outputs.json`.
- [x] Survey prior art (Graphify and symbol-impact MCP servers) and document the differentiation in `plan.md` and `README.md`.

#### Phase 1: Indexer and graph — COMPLETED (`b087c48`, `0d38e16`, `ea49bf2`, `8146fc4`)
- [x] Walk repo (`git ls-files` preferred + `.gitignore` fallback), parse with `ast`, record definitions with line ranges including decorator ranges.
- [x] Resolve imports, `__init__.py` + `*` re-exports, `src/` layout, inheritance/`super()`, `@overload` dedup, builtins, decorators, and preserve unresolved attribute/string calls as `name-match-only`.
- [x] Build `NetworkX` graph and verify exact matches against `expected_outputs.json`.
- [x] Implement SHA-256 per-file AST fact cache (`.blastradius/cache.json`) with incremental re-parse, atomic `os.replace` writes, and read-only memory fallback.

#### Phase 2: Tools — COMPLETED (`b087c48`, `8146fc4`)
- [x] Implement `get_symbol_callers`, `get_blast_radius`, and `get_type_definition` with `repo_root` resolution chain and strict symlink/path containment.
- [x] Implement confidence tags, deterministic confidence-first sorting before the 50-item truncation cap, canonical sorted JSON, and structured `error`/`warnings`.
- [x] Cover truncation, line-range formats (`int`, `list[int]`, `"a-b"`), ambiguous bare names, BOM/CRLF/LF, >1 MB & binary guards, and containment edge cases in `tests/`.

#### Phase 3: MCP server and skill — IN PROGRESS (verification remaining)
- [x] Expose the three tools via `FastMCP` over stdio with `stderr`-only logging, `.mcp.json`, and `uvx`/console scripts.
- [x] Write `SKILL.md`, `references/output-schema.md`, and `references/limitations.md`.
- [x] Implement `scripts/install_check.py --stdio` and `evals/` (`10+10` trigger cases + `5` task eval graders).
- [ ] Verify live MCP server registration and SKILL triggering interactively in Claude Code and Cursor.

#### Phase 4: Benchmark — IN PROGRESS (live `--mode agent` run remaining)
- [x] Pin `3` open-source Python repos (`pallets/itsdangerous`, `pytest-dev/pluggy`, `pallets/click`) in `benchmarks/repos.json`.
- [x] Author `18` edit tasks (`6` per repo) with baseline test commands in `benchmarks/tasks/tasks.json`.
- [x] Implement `--mode static` and `--mode agent` harness in `benchmarks/run.py` + `tests/test_benchmarks.py`.
- [x] Run `--mode static --runs 3` (`18` tasks), commit `benchmarks/results/static_eval.json`, and publish static table in `README.md`.
- [ ] Run `--mode agent --runs 3 --workers 3` once Codex/API quota is available and commit raw A/B results under `benchmarks/results/`.

#### Phase 4.5: Hardening & CI (`AGENTS.md` compliance) — COMPLETED (`8146fc4`)
- [x] Enforce atomic cache writes, `utf-8-sig` + CRLF/LF parity, `1 MB` / `8 KB` NUL guards, symlink escape rejection, `stderr`-only logging, canonical JSON sorting, and structured errors.
- [x] Configure `ruff` + strict `mypy` in `pyproject.toml` and pass cleanly (`ruff check`, `mypy src`, `pytest` `42 passed, 3 skipped` on Windows).
- [x] Add `.github/workflows/ci.yml` covering `ubuntu-latest`, `windows-latest`, `macos-latest` × Python `3.10`, `3.13`.

#### Phase 5: Verification, Docs, and Release (`v0.1.0`) — IN PROGRESS
- [x] Publish `README.md` with limitations near top, Graphify comparison, `<5 min` install, static benchmark table, and schema docs.
- [x] **5.1 Remote CI verification:** GitHub Actions runs on `main` (`8146fc4`, `02ca6c4`, and `eb198af`) passed all 6 matrix jobs (`ubuntu-latest`, `windows-latest`, `macos-latest` × Python `3.10`, `3.13`).
- [x] **5.2 Packaging & clean install check:** built `blastradius_skill-0.1.0-py3-none-any.whl`, installed into an isolated clean venv, verified `blastradius-skill` & `blastradius` console entry points, and passed end-to-end stdio JSON-RPC handshake (`tools/list` + `get_blast_radius`) using `BLASTRADIUS_REPO_ROOT` without `PYTHONPATH`. Fixed `_extract_mcp_roots` so servers do not emit `roots/list` to clients that omit `roots` capability.
- [ ] **5.3 Client compatibility check:** verify `.mcp.json` / `claude mcp add` + `SKILL.md` in a real Claude Code and Cursor session against a sample repo (interactive client environment required; neither CLI is present on this host).
- [x] **5.4 Agent A/B decision gate:** probed `benchmarks/run.py --mode agent --runs 1 --task-ids itsdangerous-01-want-bytes`; local `codex` CLI reports usage cap exhausted until Dec 29, 2026. Per policy, ship `v0.1.0` scoped honestly to the verified 18-task static evaluation in `benchmarks/results/static_eval.json` and schedule live agent A/B runs for `v0.1.1`.
- [ ] **5.5 Tag & release `v0.1.0`:** annotated tag `v0.1.0` created on `eb198af` and pushed to `origin`; publish GitHub Release linking to `benchmarks/results/static_eval.json` and known limitations (plus optional PyPI release of `blastradius-skill`).

#### Phase 6: Early Adoption & Feedback Loop (Post-v0.1.0)
- [ ] Share `v0.1.0` with benchmark numbers and honest limitations in Claude Code and Cursor developer communities.
- [ ] Collect feedback from ~10 real users across diverse Python project layouts (Django, FastAPI, monorepos, namespace packages, heavy async).
- [ ] Log every bug/edge case and fix the top 3 accuracy or UX issues in `v0.1.x` patch releases before adding new capabilities.
- [ ] **Exit criteria to start v0.2:** cross-platform CI verified green, `v0.1.0` released, top 3 user issues resolved, and user demand confirmed for TypeScript/frontend impact analysis.

---

### v0.2 Plan: TypeScript / TSX Support & `trace_error` — CORE IMPLEMENTED

#### Architecture Preparation (Minimal Refactor, Preserving v0.1 Contracts)
- [x] **Shared discovery & fact schema:** generalized `indexer.py` (`iter_source_files`, `read_source_file`, `FileFacts` with `language` and `reexports`) dispatching `.py` to Python `ast` and `.ts`/`.tsx`/`.js`/`.jsx` to `ts_parser.py` (`tree-sitter`).
- [x] **Dependencies (`pyproject.toml`):** added `tree-sitter>=0.23` and `tree-sitter-typescript>=0.23` (TypeScript + TSX grammars with cross-platform wheels; version bumped to `0.2.0`).
- [x] **Cache compatibility:** bumped `_CACHE_VERSION = 3` in `.blastradius/cache.json` (`cache.py`) so older v0.1 caches rebuild cleanly.

#### v0.2 Phase A: TypeScript / TSX Indexing & Module Resolution
- [x] **Syntax extraction (`ts_parser.py`):**
  - Definitions: functions, arrow/function-expression bindings (`const foo = (...) => ...`), classes, methods, interfaces, type aliases, and React components.
  - Line ranges: includes decorators (`@Injectable()`) and `export`/`export default` wrappers.
  - References: call expressions (`foo()`, `this.bar()`, `super.baz()`, `obj.qux()`), `new ClassName()`, JSX component usages (`<Component />`), type annotations, `extends`/`implements`, and CommonJS `require(...)`.
- [x] **TS/JS module & path resolution (`resolver.py`):**
  - Relative ES imports, extension omission (`.ts`, `.tsx`, `.js`, `.jsx`, `.d.ts`), NodeNext `.js`->`.ts` aliasing, and directory barrel `index.ts` / `index.tsx` re-exports (`export { x } from "./y"`, `export * from "./z"`).
  - Reads repo `tsconfig.json` / `jsconfig.json` (JSONC-safe, contained inside `repo_root`) for `compilerOptions.baseUrl` and `compilerOptions.paths` (`@/* -> src/*`).
  - Skips `node_modules` and external JS/TS builtins cleanly while keeping unresolved repo-name candidates as `name-match-only`.
- [x] **Invariants:** preserves `utf-8-sig` + CRLF/LF parity, `1 MB` size cap, `8 KB` NUL check, symlink containment, deterministic sorting, `50`-item truncation cap, and all v0.1 Python tests passing.

#### v0.2 Phase B: `trace_error` MCP Tool
- [x] **New tool signature:** `trace_error(traceback_text: str, repo_path: str | None = None)` registered in `server.py` alongside the existing three tools.
- [x] **Stack frame parser (`trace_error.py`):**
  - Parses V8/Chrome/React browser stacks (including `http(s)://`, `webpack://`, `webpack-internal://`, Vite `/@fs/` + `?t=` cache-busters), Firefox `fn@path:line:col`, Node.js, and Python tracebacks.
- [x] **Safe path mapping & blast integration:**
  - Normalizes extracted paths strictly inside `repo_root` via symlink containment (skips `node_modules`, stdlib, `<anonymous>`, and out-of-repo paths cleanly in `external_frames`, emitting zero host paths).
  - Resolves each in-repo frame `(file, line)` to its innermost enclosing definition, attaches direct callers, and aggregates affected `test_files` sorted deterministically before the `50`-item cap (`truncated: bool`).
- [x] **Schema & docs update (atomic with implementation):** documented `trace_error` payload in `references/output-schema.md`, updated `SKILL.md`, `README.md`, `references/limitations.md`, and `scripts/install_check.py`.

#### v0.2 Phase C: Verification & Benchmarks
- [x] Added `tests/fixtures/mini_ts_repo/` (React/TS components, barrel `index.ts`, `tsconfig.json` `@/` paths, `.test.ts`/`.test.tsx`) + `expected_outputs_ts.json` and `tests/test_ts_and_trace_error.py`.
- [x] Added mixed Python+TS monorepo tests, error-trace containment tests, CRLF/BOM TS tests, `12+12` trigger eval cases in `evals/trigger-evals/cases.json`, and `evals/trace-error-user-card/` (`6/6` task evals passing).
- [x] Verified green GitHub Actions CI across Linux/macOS/Windows (`6/6` jobs on `f9ae19f`) and added pinned TypeScript OSS repo benchmark suite (`benchmarks/repos_ts.json`, `benchmarks/tasks/tasks_ts.json`, `benchmarks/results/static_eval_ts.json` across `sindresorhus/ky` and `immerjs/immer`, `8` tasks × `3` runs).
- [x] Verified green CI on the benchmark + `.js` TSX-grammar update commit (`6669298`, run `46518403168`).
- [x] Push annotated tag `v0.2.0` and publish GitHub Release.

---

### v0.3 Plan: Architecture Views (`get_architecture_view`) — CORE IMPLEMENTED

- [x] **Graph-derived views (`architecture.py`):** implemented `get_architecture_view_result` with `"summary"`, `"entry_points"`, `"core_modules"`, `"shared_utilities"`, `"critical_paths"`, `"module_boundaries"`, `"circular_dependencies"`, and `"layers"` (condensation DAG depth + optional `layer_rules`).
- [x] **MCP tool & schema (`server.py`, `references/output-schema.md`, `SKILL.md`, `README.md`, `scripts/install_check.py`):** registered read-only `get_architecture_view` over stdio with `repo_root` / `scope` containment, deterministic sorting, and `50`-item truncation cap.
- [x] **Tests (`tests/test_architecture.py`):** verified Python & TypeScript summary views, decorator precision, self-recursion guards, circular dependencies, boundary aggregation, configured layer violations, error/cap handling, zero stdout, and MCP registration.

---

### Post-v0.2 Roadmap Milestones (High-Level Gates)

- **v0.3 (Architecture views):** add read-only architectural query tool(s) over the existing `NetworkX` graph — entry points, core modules (fan-in rank), shared utilities, module boundary crossings, circular dependencies (SCCs), and inferred/configured layer violations.
- **v0.4 (Pillar 2 — Prediction):** surface hidden contracts (shared module state, config/env keys, schema/API boundary edges) and explainable risk scoring per symbol/change without hiding low-confidence candidates.
- **v0.5 (Pillar 3 — Post-edit verification):** compare pre-edit blast-radius predictions against `git diff` + actual test outcomes (`pytest` / `vitest`) to measure real hit rate and calibrate risk weights.

---

## 10. Risks

- **Precision problems inflate results.** Too many false callers can make agents do more work. *Mitigation:* confidence tags, confidence-first sorting before truncation, and benchmarks tracking false positives.
- **Overclaiming.** Users will hit dynamic dispatch, pytest fixtures, or source-mapped frontend code static analysis cannot see. *Mitigation:* prominent completeness statement in `SKILL.md` and top of `README.md`.
- **Scope creep.** Architecture views, risk scoring, and TS work before releasing and testing `v0.1.0` delay real feedback. *Mitigation:* `AGENTS.md` forbids unscheduled feature code; `v0.2` remains gated on Phase 5–6 completion.
- **Platform/filesystem divergence.** Symlinks, `git` availability, CRLF endings, and path separators vary across Windows/macOS/Linux. *Mitigation:* POSIX normalization, `os.replace` cache writes, non-privileged containment guards, and 6-job CI matrix across all three OSes.
- **Cross-language graph bloat in v0.2.** Frontend repos have large `node_modules` and generated bundles. *Mitigation:* strict ignored directories, `.gitignore` precedence, `1 MB` size limit, and isolated parser adapters.
- **Adoption.** An unused or hard-to-wire MCP server does nothing. *Mitigation:* concise `SKILL.md` triggers, `uvx` + `.mcp.json` quickstart, and `install_check.py --stdio`.

---

## 11. Decisions & open questions

1. **PyPI / distribution name — RESOLVED:** `blastradius-skill` (`blastradius` and `blastradius-skill` console/uvx entry points in `pyproject.toml`), avoiding conflict with existing `BlastRadius` and `blastradius-mcp` PyPI packages.
2. **License — RESOLVED:** MIT (`LICENSE`).
3. **v0.1 Benchmark repos — RESOLVED:** `pallets/itsdangerous` (`672971d`), `pytest-dev/pluggy` (`baa68a2`), and `pallets/click` (`08b803c`), configured in `benchmarks/repos.json`.
4. **Graphify compatibility — DEFERRED:** Keep BlastRadius's own `.blastradius/cache.json` format for v0.1–v0.2; revisit Graphify export/import only if user feedback asks for it.
5. **PyPI upload vs GitHub `uvx` for `v0.1.0` — OPEN (Phase 5):** Decide whether to publish `blastradius-skill` directly to PyPI (shortening install to `uvx blastradius-skill`) alongside the GitHub Release, or launch GitHub-first (`uvx --from git+...`).
6. **Live `--mode agent` runner & quota — OPEN (Phase 5):** Re-run `benchmarks/run.py --mode agent --runs 3` once Codex/API quota resets (or verify an alternative supported CLI flag) before publishing any live token/turn comparison.
7. **v0.2 `tsconfig.json` & source-map scope — OPEN (v0.2 start):** Confirm whether `v0.2.0` uses pure `tsconfig.json` `paths` + `baseUrl` or also parses Vite/Next alias files, and whether `trace_error` supports inline `.map` lookup as `v0.2.1`.

---

## 12. Publishing & Release Checklist (`v0.1.0`)

Repository [`amitkumar-ak-55/blast-radius`](https://github.com/amitkumar-ak-55/blast-radius) has 6/6 green GitHub Actions CI matrix jobs, clean-venv wheel verification complete, and annotated tag `v0.1.0` pushed on `eb198af`. Remaining release steps:

1. **Interactive client check (owner environment):** verify `.mcp.json` / `claude mcp add` and `SKILL.md` in Claude Code and Cursor on a real Python repo.
2. **Create GitHub Release (`v0.1.0`):** link `benchmarks/results/static_eval.json`, summarize observed static metrics honestly (repo, task count, run count), and link `references/limitations.md`.
3. *(Optional)* Publish `blastradius-skill` to PyPI and update `.mcp.json` / `README.md` quickstart if publishing to PyPI for `v0.1.0`.
4. *(Deferred to `v0.1.1` once Codex quota resets)* Run `python benchmarks/run.py --mode agent --runs 3 --workers 3`, commit raw `agent_eval.json`, and update `README.md`.

---

## 13. Immediate next steps

1. Publish the GitHub Release for tag **`v0.1.0`** scoped to the committed 18-task static evaluation (and decide whether to publish `blastradius-skill` to PyPI).
2. Smoke-test `.mcp.json` + `SKILL.md` in a live Claude Code / Cursor session.
3. Begin Phase 6 feedback collection with ~10 real users (and `v0.1.1` live A/B benchmark once Codex quota resets) before starting **`v0.2` (TypeScript/TSX + `trace_error`)**.
