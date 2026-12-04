# BlastRadius: Project Plan (v2.2)

BlastRadius is an installable agent skill backed by a local MCP server. Before a coding agent edits code, it asks BlastRadius what depends on that code, and gets back the files, call sites, and tests that must be checked. The agent then makes the change with that list in hand.

Published as an open-source GitHub repository ([`amitkumar-ak-55/blast-radius`](https://github.com/amitkumar-ak-55/blast-radius), distribution name `blastradius-skill`) that developers install the way they install other agent skills and MCP servers.

---

## Current Status Snapshot

- **Current version:** `1.0.0` on `main` (PR #1 merged at `0ead1b5`; GitHub tags/releases `v0.1.0`, `v0.2.0`, and `v1.0.0` published)
- **Completed:** `v0.1.0`–`v0.5.0` (Python/TS indexing, architecture views, hidden contracts, risk calibration, post-edit verifier), `v0.6.0` (Pareto reverse traversal, LKG cache, `_CACHE_VERSION = 6`, FastAPI/Pydantic), `v0.7.0` (consolidated 5-tool MCP surface: `get_blast_radius`, `get_symbol_context`, `verify_edit_impact`, `trace_error`, `get_architecture_view`; Next.js/React, blind spots, diff containment, optional CLI typecheck with `typecheck_status`), `v0.8.0` (Git co-change, passive `.coverage`/V8/Istanbul coverage, Claude `PreToolUse` hook, portable `blastradius init`/`doctor`/`serve`), and `v1.0.0` (`fullstack_rbac_repo` fixture, `--suite fullstack` & pinned 9-commit `--mode git-replay`)
- **Verified locally (`win32`, Python `3.14.5`):** `pytest -q` (`99 passed, 3 skipped`), `mypy src/blastradius` (`30` source files), `ruff check src tests`, `evals/run_evals.py` (`6/6` task evals, `14+14` trigger cases), `blastradius doctor`, and `scripts/install_check.py --stdio`
- **Verified in GitHub Actions CI:** 6/6 matrix jobs passed on PR #1 and merged `main` (`0ead1b5`, `ubuntu-latest`, `macos-latest`, `windows-latest` × Python `3.10`, `3.13`)
- **Next step:** run live `benchmarks/run.py --mode agent` A/B evaluations when CLI/API quota is available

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
- [x] **Evals:** `14` positive + `14` negative trigger evals (`evals/trigger-evals/cases.json`), `5` task evals on the fixture repo, and `evals/run_evals.py`.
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

Parsed per-file AST facts (definitions, imports, raw call sites, type/decorator/string refs, line ranges, framework metadata) are cached under `<repo_root>/.blastradius/cache.json` (`_CACHE_VERSION = 6`) keyed by each file's SHA-256 content hash, with `<repo_root>/.blastradius/.gitignore` containing `*`.

Cache and discovery invariants:
1. Prefer `git ls-files --cached --others --exclude-standard` when in a git repo with `git` installed; otherwise walk without following directory symlinks and apply a documented subset of `.gitignore`.
2. Always skip ignored directories (`.git`, `.hg`, `.svn`, `.venv`, `venv`, `env`, `node_modules`, `__pycache__`, `.mypy_cache`, `.pytest_cache`, `.ruff_cache`, `.blastradius`, `dist`, `build`, `*.egg-info`), symlinks escaping `repo_root`, binary files (NUL bytes in first 8 KB), and Python files `> 1 MB` (recording warnings).
3. Decode with `utf-8-sig` (preserving BOM compatibility without `errors="replace"`) and normalize CRLF/LF line endings consistently.
4. On query, compare SHA-256 file hashes against `cache.json`, re-parse only modified files, drop deleted files, and re-resolve cross-file edges in memory.
5. Write `cache.json` atomically via temp file in `.blastradius/` + `os.replace`; fall back to in-memory indexing with a warning if the repo is read-only.

### 6.4 Query layer

- Name-to-node lookup (`module.Class.method`, `Class.method`, bare name) and `NetworkX` directed graph + reverse adjacency lookup exposed through the consolidated 5-tool MCP surface (`get_blast_radius`, `get_symbol_context`, `verify_edit_impact`, `trace_error`, `get_architecture_view`).
- `get_blast_radius` accepts `int`, `list[int]`, or `"start-end"` line ranges, maps lines to innermost enclosing definitions (including decorator ranges), runs Pareto reverse BFS over call, import, inheritance, DI, contract, and type-reference edges, collects affected test files, sorts deterministically (`direct` -> `via-import` -> `name-match-only`, then path and line), and caps at `50` items (`truncated: bool`).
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

### 6.7 Repository layout (`v1.0.0`)

```text
blastradius/
├── .github/workflows/ci.yml  # Linux/macOS/Windows × Python 3.10/3.13 CI
├── .mcp.json                 # drop-in uvx MCP client configuration
├── AGENTS.md                 # engineering, cross-platform, and verification rules
├── LICENSE                   # MIT
├── README.md                 # limitations, Graphify diff, quickstart, static benchmarks
├── SKILL.md                  # agent trigger rules, confidence tags, completeness note
├── plan.md                   # this project plan
├── pyproject.toml            # blastradius-skill 1.0.0 package, ruff, mypy, pytest config
├── src/blastradius/
│   ├── __init__.py           # __version__ = "1.0.0"
│   ├── server.py             # FastMCP stdio server (5 consolidated tools), repo_root resolution
│   ├── cli.py                # CLI entry points: serve (default), init, doctor
│   ├── indexer.py            # shared repo walk/git ls-files, Python ast facts, file guards
│   ├── ts_parser.py          # tree-sitter TypeScript/TSX/JS/JSX parser
│   ├── resolver.py           # Python + TS/JS imports, tsconfig paths, inheritance, MRO
│   ├── graph.py              # NetworkX directed graph + Pareto reverse traversal
│   ├── blast.py              # line-range mapping, 2-tier hub packing, deterministic sort & cap
│   ├── trace_error.py        # browser/Node/Python stack frame parser & caller mapper
│   ├── architecture.py       # graph-derived architecture & calibration views
│   ├── risk.py               # hidden contracts & explainable risk scorer
│   ├── verify.py             # post-edit diff/test verifier, typecheck status & risk calibrator
│   ├── verify_checks.py      # diff containment & AST-diff change reconciliation
│   ├── verify_typecheck.py   # optional local/PATH basedpyright/pyright/tsc runner
│   ├── git_cochange.py       # time-decayed code-only Git co-change coupling
│   ├── coverage_map.py       # symbol-keyed passive test coverage integration
│   ├── coverage_parsers.py   # SQLite .coverage + V8/Istanbul coverage readers
│   ├── cache.py              # atomic SHA-256 cache (_CACHE_VERSION = 6) & calibration store
│   ├── extractors/           # FastAPI/Pydantic, Next.js/React, and Python/TS blind-spot extractors
│   └── hooks/                # stdlib-only Claude PreToolUse guard (claude_pre_edit.py)
├── references/
│   ├── limitations.md        # static AST limitations & completeness guarantee
│   └── output-schema.md      # deterministic JSON schema for every tool
├── scripts/
│   └── install_check.py      # install, stdout-silence, and --stdio MCP smoke verifier
├── tests/
│   ├── fixtures/
│   │   ├── mini_repo/            # 12-file Python fixture repo
│   │   ├── mini_ts_repo/         # TypeScript/TSX fixture repo
│   │   ├── fullstack_rbac_repo/  # 26-file FastAPI + Next.js RBAC monorepo fixture
│   │   ├── typecheck_samples/    # real captured basedpyright + tsc output samples
│   │   ├── expected_outputs.json
│   │   └── expected_outputs_ts.json
│   └── test_*.py             # fixture exact-match, v0.6-v1.0 features, evals, benchmarks
├── evals/
│   ├── run_evals.py          # executes all task eval graders & validates trigger cases
│   ├── trigger-evals/cases.json  # 14 positive + 14 negative near-miss prompts
│   └── <case-name>/          # 6 task evals (prompt.md, case.yaml, graders/grade.py)
└── benchmarks/
    ├── repos.json            # 3 pinned Python repos (itsdangerous, pluggy, click)
    ├── repos_ts.json         # 2 pinned TS repos (ky, immer)
    ├── tasks/
    │   ├── tasks.json              # 18 Python refactoring tasks with test commands
    │   ├── tasks_ts.json           # 8 TypeScript refactoring tasks
    │   ├── tasks_fullstack.json    # 8 full-stack RBAC tasks
    │   └── git_replay_commits.json # 9 pinned pre-v1.0.0 commits
    ├── eval_modes.py         # full-stack static & pinned git-replay evaluators
    ├── run.py                # --mode static, git-replay, and agent A/B harness
    └── results/              # committed static_eval, static_eval_ts, fullstack_eval, git_replay_eval JSONs
```

---

## 7. Evaluation

- [x] **Trigger evals (`evals/trigger-evals/cases.json`):** `14` positive prompts and `14` negative near-misses validated by `evals/run_evals.py` and `tests/test_evals.py`.
- [x] **Task evals (`evals/*/graders/grade.py`):** `6` automated task eval cases (`mini_repo` + `mini_ts_repo`) checking exact caller lists, confidence order before truncation, decorator edits, signature/contract queries, and `trace_error` (`6/6` passing).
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
- [x] Added mixed Python+TS monorepo tests, error-trace containment tests, CRLF/BOM TS tests, `14+14` trigger eval cases in `evals/trigger-evals/cases.json`, and `evals/trace-error-user-card/` (`6/6` task evals passing).
- [x] Verified green GitHub Actions CI across Linux/macOS/Windows (`6/6` jobs on `f9ae19f`) and added pinned TypeScript OSS repo benchmark suite (`benchmarks/repos_ts.json`, `benchmarks/tasks/tasks_ts.json`, `benchmarks/results/static_eval_ts.json` across `sindresorhus/ky` and `immerjs/immer`, `8` tasks × `3` runs).
- [x] Verified green CI on the benchmark + `.js` TSX-grammar update commit (`6669298`, run `46518403168`).
- [x] Push annotated tag `v0.2.0` and publish GitHub Release.

---

### v0.3 Plan: Architecture Views (`get_architecture_view`) — CORE IMPLEMENTED

- [x] **Graph-derived views (`architecture.py`):** implemented `get_architecture_view_result` with `"summary"`, `"entry_points"`, `"core_modules"`, `"shared_utilities"`, `"critical_paths"`, `"module_boundaries"`, `"circular_dependencies"`, and `"layers"` (condensation DAG depth + optional `layer_rules`).
- [x] **MCP tool & schema (`server.py`, `references/output-schema.md`, `SKILL.md`, `README.md`, `scripts/install_check.py`):** registered read-only `get_architecture_view` over stdio with `repo_root` / `scope` containment, deterministic sorting, and `50`-item truncation cap.
- [x] **Tests (`tests/test_architecture.py`):** verified Python & TypeScript summary views, decorator precision, self-recursion guards, circular dependencies, boundary aggregation, configured layer violations, error/cap handling, zero stdout, and MCP registration.
- [ ] **v0.3.0 Release Gate:** confirm 6/6 GitHub Actions CI matrix jobs pass on `66c7580`, create and push annotated tag `v0.3.0`, and publish the `v0.3.0` GitHub Release.

---

### v0.4 Detailed Implementation Blueprint: Pillar 2 — Hidden Contracts & Explainable Risk Scoring — CORE IMPLEMENTED (`0.4.0`)

**Goal:** Answer *"What non-obvious contracts couple this code, and how risky is changing these lines?"* without adding external runtime dependencies, without mutating user repos, and without ever dropping or down-ranking `name-match-only` matches from `get_blast_radius` / `get_symbol_callers`.

**Hard Constraints (must hold across every file below):**
1. **Zero new dependencies:** use only Python stdlib + `networkx` + `mcp` + `tree-sitter` + `tree-sitter-typescript` already in `pyproject.toml`.
2. **Zero regression to v0.1–v0.3:** do NOT add virtual contract nodes into `BlastGraph.get_callers()` or `BlastGraph.get_reverse_dependencies()` edge traversal; keep contract indexes in dedicated lookup structures so existing `expected_outputs.json`, `expected_outputs_ts.json`, and `evals/` pass identically.
3. **100% deterministic output:** every list sorted before applying `DEFAULT_CAP = 50`, every dict wrapped in `canonicalize_dict`, `truncated: bool` always present, POSIX relative paths only, zero timestamps or absolute paths, zero writes to `stdout` (`stderr` logging only).
4. **Python 3.10+ & strict mypy/ruff:** annotate every function/method parameter and return type (`disallow_untyped_defs = true`), keep lines `<= 99` chars (`ruff`).

---

#### Step 1: Bump Version & Cache Schema (`pyproject.toml`, `__init__.py`, `cache.py`)

1. **`pyproject.toml` (line 7):** change `version = "0.3.0"` -> `version = "0.4.0"`.
2. **`src/blastradius/__init__.py` (line 3):** change `__version__ = "0.3.0"` -> `__version__ = "0.4.0"`.
3. **`src/blastradius/cache.py`:**
   - Bump `_CACHE_VERSION = 4` (line 25) so existing v3 `.blastradius/cache.json` files rebuild cleanly with the new contract facts.
   - Import `ContractEndpoint`, `EnvKeyRef`, `StateAccess` from `blastradius.indexer`.
   - In `deserialize_file_facts(data: dict[str, Any]) -> FileFacts` (lines 131–174), deserialize:
     ```python
     env_refs=[EnvKeyRef(**e) for e in data.get("env_refs", [])],
     state_accesses=[StateAccess(**s) for s in data.get("state_accesses", [])],
     contract_endpoints=[ContractEndpoint(**c) for c in data.get("contract_endpoints", [])],
     ```
   - `serialize_file_facts` uses `dataclasses.asdict(facts)`, so adding dataclass fields to `FileFacts` serializes automatically.

---

#### Step 2: Add Hidden-Contract Dataclasses & Python Extraction (`src/blastradius/indexer.py`)

1. **Add 3 dataclasses in `src/blastradius/indexer.py` (right after `Assignment` around line 90):**
   ```python
   @dataclass
   class EnvKeyRef:
       """An environment or config key read/write extracted from AST."""

       key: str
       file: str
       line: int
       enclosing_function: str
       access_kind: str  # "read" | "write"
       snippet: str = ""


   @dataclass
   class StateAccess:
       """An in-function read/mutation of module-level state."""

       symbol_name: str
       file: str
       line: int
       enclosing_function: str
       access_kind: str  # "global_stmt" | "mutated_global"
       snippet: str = ""


   @dataclass
   class ContractEndpoint:
       """An HTTP/RPC route handler or outbound client endpoint reference."""

       protocol: str  # "http" | "rpc"
       role: str  # "server" | "client"
       method: str  # "GET" | "POST" | "PUT" | "PATCH" | "DELETE" | "ANY" | "RPC"
       path: str  # normalized path e.g. "/api/users" or tool name
       symbol: str  # enclosing qualified or local function name
       file: str
       line: int
   ```
2. **Extend `FileFacts` (lines 93–109) with:**
   ```python
   env_refs: list[EnvKeyRef] = field(default_factory=list)
   state_accesses: list[StateAccess] = field(default_factory=list)
   contract_endpoints: list[ContractEndpoint] = field(default_factory=list)
   ```
3. **Add Python AST extraction in `_PythonFactVisitor` (`src/blastradius/indexer.py`):**
   - **Track module-level names:** in `_PythonFactVisitor.__init__`, add `self._module_globals: set[str] = set()` populated before visiting function bodies (or record `target.id` in `visit_Assign` / `visit_AnnAssign` whenever `not self._scope_stack`). Note: doing a quick pre-pass over top-level `tree.body` (`ast.Assign`, `ast.AnnAssign`) inside `parse_python_source` ensures forward-referenced module globals defined below a function are still recognized!
   - **Global statements (`visit_Global`):**
     ```python
     def visit_Global(self, node: ast.Global) -> None:
         if self._scope_stack:
             for name in node.names:
                 self.facts.state_accesses.append(
                     StateAccess(
                         symbol_name=name,
                         file=self.file,
                         line=node.lineno,
                         enclosing_function=self._current_scope,
                         access_kind="global_stmt",
                         snippet=_snippet_at(self._lines, node.lineno),
                     )
                 )
         self.generic_visit(node)
     ```
   - **Module-global mutations inside functions (`visit_Subscript` in `ast.Store`/`ast.Del`, `visit_AugAssign`, and mutating method calls):**
     - In `visit_Assign` (when `self._scope_stack` is non-empty): if target is `ast.Subscript(value=ast.Name(id=var))` and `var in self._module_globals`, emit `StateAccess(..., access_kind="mutated_global")`.
     - In `visit_AugAssign`: if target is `ast.Name(id=var)` or `ast.Subscript(value=ast.Name(id=var))` and `var in self._module_globals` and `self._scope_stack`, emit `StateAccess(..., access_kind="mutated_global")`.
     - In `visit_Call`: if `node.func` is `ast.Attribute(value=ast.Name(id=var), attr=method)` where `var in self._module_globals` and `method in {"append", "extend", "insert", "pop", "remove", "clear", "update", "setdefault", "add", "discard"}` and `self._scope_stack`, emit `StateAccess(..., access_kind="mutated_global")`.
   - **Environment key reads & writes:**
     - Helper `_extract_env_key_from_call(node: ast.Call) -> tuple[str, str] | None`:
       - Match `os.getenv("KEY", ...)` or `os.environ.get("KEY", ...)` -> `(key, "read")`
       - Match `os.environ.setdefault("KEY", ...)` / `os.environ.pop("KEY", ...)` -> `(key, "write")`
       - Only when first argument (`node.args[0]`, or `key=` keyword) is an `ast.Constant` with `isinstance(val, str)` and `val.strip()`.
     - Helper `_extract_env_key_from_subscript(node: ast.Subscript) -> tuple[str, str] | None`:
       - Match `os.environ["KEY"]` (`_expr_name(node.value) == "os.environ"` and `isinstance(node.slice, ast.Constant)` with `str` value). Access kind is `"write"` if `isinstance(node.ctx, (ast.Store, ast.Del))` else `"read"`.
     - Record matching `EnvKeyRef` in `visit_Call` and `visit_Subscript`.
     - **Important `ast.NodeVisitor` invariant:** end `visit_Global`, `visit_Subscript`, and `visit_AugAssign` with `self.generic_visit(node)` so nested calls/subscripts inside RHS expressions are never skipped.
   - **HTTP/RPC route endpoints (`ContractEndpoint`):**
     - In `visit_FunctionDef` / `visit_AsyncFunctionDef`: inspect each decorator AST node in `node.decorator_list`.
       - If decorator is `ast.Call` with `_expr_name(dec.func)` ending in `.get`, `.post`, `.put`, `.patch`, `.delete`, `.route`, or `.tool` (case-insensitive):
         - Extract first positional string literal `path` (or `path=` keyword). If method is `route`, inspect `methods=[...]` keyword list (default `"ANY"`); for `.tool`, emit `protocol="rpc", role="server", method="RPC", path=node.name`.
         - Emit `ContractEndpoint(protocol="http", role="server", method=..., path=..., symbol=..., file=self.file, line=node.lineno)`.
     - In `visit_Call`: detect outbound client calls `requests.get("/...")`, `httpx.post("/...")`, `client.get("/...")` when `_expr_name(node.func)` ends in `.get`, `.post`, `.put`, `.patch`, `.delete` AND first string arg starts with `"/"` or `"/api"` (or `"http"` where path can be parsed via `urllib.parse.urlparse(arg).path`). Emit `ContractEndpoint(protocol="http", role="client", ...)`.

---

#### Step 3: Add Mirror TypeScript / JS Extraction (`src/blastradius/ts_parser.py`)

1. Import `ContractEndpoint`, `EnvKeyRef`, `StateAccess` from `blastradius.indexer`.
2. **Pre-collect module-level globals (`_collect_ts_module_globals(root)`):**
   - Scan direct children of `program` (`lexical_declaration`, `variable_declaration`) for top-level variable names (excluding function/arrow bindings already recorded as functions).
3. **In `_TsFactExtractor._visit_node`:**
   - **Env keys:**
     - `member_expression` matching `process.env.KEY` or `import.meta.env.KEY` -> `EnvKeyRef(..., access_kind="read")` (or `"write"` if parent is `assignment_expression` left side).
     - `subscript_expression` matching `process.env["KEY"]` or `import.meta.env["KEY"]` with string literal -> `EnvKeyRef`.
   - **Mutated module state inside functions:**
     - Inside `self._scope_stack`: `call_expression` `<var>.(set|delete|clear|push|pop|splice|unshift|add)(...)` where `<var>` is in `self._module_globals`, OR `assignment_expression` whose left side is `<var>[...]` or `<var>.<prop>` -> `StateAccess(..., access_kind="mutated_global")`.
   - **HTTP client/server endpoints:**
     - `call_expression` where `raw` is `fetch`: extract first string arg starting with `"/"` -> `ContractEndpoint(protocol="http", role="client", method="ANY", path=clean_path, ...)`. (Strip query string via `arg.split("?", 1)[0]`).
     - `call_expression` where `raw` ends in `.(get|post|put|patch|delete)` and first arg is a string starting with `"/"`:
       - If receiver is `axios` or `api` or `http` or `client`, emit `role="client"`; if receiver is `app` or `router` or `fastify`, emit `role="server"` (normalize Express params like `:id` -> `{param}` during matching, keeping raw `path` in `ContractEndpoint.path`).

---

#### Step 4: Index Contracts in `BlastGraph` (`src/blastradius/graph.py`)

Add a clean, read-only contract lookup section to `BlastGraph` (no changes to `_graph` call/import edges so all v0.1–v0.3 behavior is preserved):

1. Define dataclasses in `src/blastradius/graph.py`:
   ```python
   @dataclass
   class ContractMatch:
       """A hidden coupling contract linking two or more repository sites."""

       kind: str  # "shared_env" | "shared_state" | "api_contract"
       name: str  # env key, state symbol, or "METHOD /path"
       confidence: str  # "direct" | "name-match-only"
       sites: list[dict[str, Any]]  # sorted [{"file", "line", "role", "symbol"}]
   ```
2. In `BlastGraph.__init__`:
   - Build `_env_by_key: dict[str, list[EnvKeyRef]]` across all `file_facts`.
   - Build `_state_by_key: dict[tuple[str, str], list[StateAccess]]` keyed by `(declaring_file, symbol_name)` (resolve imported module-level variables when `import` maps `var` back to `declaring_file`; fallback to bare `( "", symbol_name )` as `"name-match-only"`).
   - Build `_endpoints_by_norm_path: dict[str, list[ContractEndpoint]]` normalizing `/api/users/{id}` and `/api/users/:id` and `/api/users/${...}` -> `/api/users/{}` for matching.
3. Add helper `BlastGraph.get_hidden_contracts(self, scope: str = "repo", filepath: str | None = None) -> list[ContractMatch]`:
   - Include `shared_env` whenever an env key appears in `>= 2` distinct non-test files (or read + write across distinct functions). Confidence: `"direct"`.
   - Include `shared_state` whenever module state has `>= 2` `StateAccess` sites across distinct functions (or `>= 1` mutation inside a function). Confidence: `"direct"` when `(declaring_file, symbol_name)` resolved, `"name-match-only"` if unmatched across files.
   - Include `api_contract` whenever a normalized endpoint path matches both `"server"` and `"client"` endpoints (or `>= 2` server handlers on the same normalized path). Confidence: `"direct"` if exact path + method match (or `"ANY"`), `"name-match-only"` if parameterized/template path fallback.
   - Filter by `filepath` (if provided, keep contracts where at least one site has `site["file"] == filepath`) and `scope` (keep contracts where at least one site matches `scope`).
   - Sort deterministically: `(CONFIDENCE_ORDER[c.confidence], c.kind, c.name)`.

---

#### Step 5: Implement `src/blastradius/risk.py`

Create `src/blastradius/risk.py` with two clean entry-point functions:

1. **`get_hidden_contracts_result(graph: BlastGraph, filepath: str | None = None, scope: str = "repo", repo_root: Path | None = None, cap: int = DEFAULT_CAP) -> dict[str, Any]`**
   - Validate `cap >= 1`.
   - Normalize `filepath` via `normalize_rel_filepath(filepath, repo_root)` if provided; normalize `scope` via `normalize_scope(scope, repo_root)`.
   - Call `graph.get_hidden_contracts(scope=norm_scope, filepath=norm_file)`.
   - Split/format contracts deterministically, apply `cap` (`truncated: bool = len(contracts) > cap`), return:
     ```json
     {
       "contracts": [
         {
           "confidence": "direct",
           "kind": "shared_env",
           "name": "JWT_SECRET",
           "sites": [
             {"file": "auth.py", "line": 12, "role": "read", "symbol": "auth.create_token"}
           ]
         }
       ],
       "scope": "repo",
       "total_contracts": 1,
       "truncated": false
     }
     ```
2. **`assess_change_risk_result(filepath: str, modified_lines: int | list[int] | str, graph: BlastGraph, cap: int = DEFAULT_CAP, repo_root: Path | None = None) -> dict[str, Any]`**
   - Validate `cap >= 1`.
   - **Reuse `blast.py` (no duplicate BFS logic):** factor `compute_blast_radius` in `src/blastradius/blast.py` over a helper `_compute_blast_radius_full(rel_filepath, parsed_lines, graph)` returning `(source_definitions, affected_objs, test_files)` uncapped; have both `compute_blast_radius` and `assess_change_risk_result` call it. That preserves `affected`, `source_definitions`, `test_files`, `total_affected`, `truncated` verbatim while keeping `risk_score` independent of `cap`! *(Invariant: risk score depends on the full static graph, never on pagination/truncation cap.)*
   - Compute the **5 deterministic risk factors** (integer points, sum capped at `100`):
     - `blast_radius` (max `35`): `min(20, direct_callers * 4) + min(15, round(total_affected * 1.5))` where `direct_callers` counts uncapped `a.confidence == "direct"` items in `affected_objs`.
     - `test_coverage` (max `20`): `0` if `len(test_files) >= 2` else (`10` if `len(test_files) == 1` else `20`)
     - `entry_exposure` (max `15`): `15` if any source definition has an entry decorator (`_has_entry_decorator` from `architecture.py`) or is referenced by an `api_contract` server endpoint; else `5` if affected files cross package boundaries (`_boundary_for_file`); else `0`.
     - `hidden_contracts` (max `20`): `min(10, state_contracts * 5) + min(5, env_contracts * 2) + min(5, api_contracts * 5)` (matching contracts touching `filepath` / `source_definitions`).
     - `static_uncertainty` (max `10`): `min(10, name_match_only_count * 2)` across `affected_objs` + matching `contracts`.
   - Map `risk_score = min(100, sum(f["points"] for f in factors))` to `risk_level`:
     - `>= 75` -> `"critical"`
     - `>= 50` -> `"high"`
     - `>= 25` -> `"medium"`
     - `< 25` -> `"low"`
   - Return canonicalized dict:
     ```json
     {
       "affected": [...],
       "factors": [
         {"max_points": 35, "name": "blast_radius", "points": 16, "reason": "2 direct callers, 5 total affected symbols"},
         {"max_points": 15, "name": "entry_exposure", "points": 5, "reason": "crosses package boundary"},
         {"max_points": 20, "name": "hidden_contracts", "points": 5, "reason": "1 shared state contract"},
         {"max_points": 10, "name": "static_uncertainty", "points": 0, "reason": "0 name-match-only candidates"},
         {"max_points": 20, "name": "test_coverage", "points": 10, "reason": "1 affected test file found"}
       ],
       "hidden_contracts": [...],
       "risk_level": "medium",
       "risk_score": 36,
       "source_definitions": [...],
       "test_files": [...],
       "total_affected": 5,
       "total_contracts": 1,
       "truncated": false
     }
     ```

---

#### Step 6: Wire MCP Tools & Update Docs (`server.py`, `output-schema.md`, `limitations.md`, `SKILL.md`, `README.md`, `install_check.py`)

1. **`src/blastradius/server.py`:**
   - Add synchronous helpers `run_assess_change_risk(...)` and `run_get_hidden_contracts(...)` with `try ... except (ValueError, OSError)` structured error fallbacks:
     - `run_assess_change_risk` error payload: `{"affected": [], "error": str(exc), "factors": [], "hidden_contracts": [], "risk_level": "low", "risk_score": 0, "source_definitions": [], "test_files": [], "total_affected": 0, "total_contracts": 0, "truncated": False}`.
     - `run_get_hidden_contracts` error payload: `{"contracts": [], "error": str(exc), "scope": scope or "repo", "total_contracts": 0, "truncated": False}`.
   - Merge `warnings` identically to `run_get_blast_radius`.
   - Register `@mcp.tool(annotations=_READ_ONLY_TOOL)` async wrappers:
     - `assess_change_risk(filepath: str, modified_lines: int | list[int] | str, repo_path: str | None = None, ctx: Context | None = None) -> dict[str, Any]`
     - `get_hidden_contracts(filepath: str | None = None, scope: str = "repo", repo_path: str | None = None, ctx: Context | None = None) -> dict[str, Any]`
2. **`references/output-schema.md`:** Document full JSON payload schemas for `assess_change_risk` and `get_hidden_contracts`.
3. **`references/limitations.md` & `SKILL.md` & `README.md`:**
   - State clearly that `assess_change_risk` and `get_hidden_contracts` use static AST/tree-sitter rules (constant env key strings, static module globals, literal route/fetch paths) — dynamic config loading (`os.environ[var]`, `ConfigParser`, runtime `fetch(baseUrl + path)`) is outside static visibility.
   - Add tool entries under `## When to Use These Tools` in `SKILL.md` and `## MCP Tools` in `README.md`.
4. **`scripts/install_check.py`:** Add `"assess_change_risk"` and `"get_hidden_contracts"` to `expected_tools` (line 94).

---

#### Step 7: Tests & Verification (`tests/test_risk_and_contracts.py`)

Create `tests/test_risk_and_contracts.py` covering every edge case required by `AGENTS.md`:
1. **Python hidden contracts:** `os.environ["SECRET"]` + `os.getenv("SECRET")` across two files -> `shared_env`; `global CACHE` / `CACHE[k] = v` inside function -> `shared_state`; `@app.get("/api/items")` + `requests.get("/api/items")` -> `api_contract`.
2. **TypeScript/JS hidden contracts:** `process.env.API_KEY` + `import.meta.env.API_KEY`, top-level `const cache = new Map()` mutated via `cache.set(...)`, Express `router.post("/api/orders")` + `fetch("/api/orders")` -> `api_contract`.
3. **Cache round-trip (`_CACHE_VERSION = 4`):** index twice in `tmp_path` (`_graph_cache.clear()` between calls), verify second run loads `env_refs`, `state_accesses`, `contract_endpoints` from `.blastradius/cache.json` identically.
4. **Risk scoring invariants:**
   - Untested high-fan-in endpoint scores `"high"` / `"critical"` (`risk_score >= 50`) while tested leaf helper scores `"low"` (`risk_score < 25`).
   - `risk_score` and `factors` stay **identical** when `cap=1` (`truncated: True`) vs `cap=50`.
   - `factors` sum equals `risk_score` (capped at `100`), every factor has `0 <= points <= max_points`.
   - `name-match-only` matches remain in `affected` and add to `static_uncertainty` without being dropped.
5. **Security & cross-platform parity:**
   - Path containment (`filepath="../outside"`, `scope="../outside"`, symlink escape) returns structured `error` with `truncated: False`.
   - CRLF vs LF and UTF-8 BOM files produce byte-identical JSON.
   - MCP registration (`assess_change_risk`, `get_hidden_contracts` in `mcp._tool_manager.list_tools()`) and `_run_coro_sync` (no `asyncio.run` on Windows sandbox) emit zero `stdout`.
6. **Final verification command sequence:**
   - `pytest -q` (full suite passes with 0 failures)
   - `ruff check --no-cache .` (`All checks passed!`)
   - `mypy --cache-dir=$env:TEMP\mypy_cache src` (`0 issues`)
   - `python evals/run_evals.py` (`>= 6/6` task evals, `14+14` trigger cases)
   - `python scripts/install_check.py --stdio` (`Install check passed.`)

---

### v0.5 Detailed Implementation Blueprint: Pillar 3 — Post-Edit Verification & Calibration — CORE IMPLEMENTED (`0.5.0`)

**Goal:** Close the edit feedback loop by comparing pre-edit BlastRadius predictions (`get_blast_radius` / `assess_change_risk`) against actual changed files/lines (`diff_text` or read-only `git diff`) and actual test outcomes (`pytest` / `vitest` / `jest` output), reporting precision/recall/missed-breakage diagnostics and calibrating future risk-factor weights from observed project history.

**Hard Constraints (must hold across every file below):**
1. **Zero new runtime dependencies:** Python stdlib (`re`, `json`, `shutil`, `subprocess`, `dataclasses`, `pathlib`) + existing dependencies only.
2. **Never execute arbitrary test runners or `git` write commands:** `verify_edit_impact` NEVER runs `pytest`, `vitest`, `npm`, or any mutating `git` subcommand (`AGENTS.md` §3). It only parses caller-supplied `test_output` / `failed_tests` / `passed_tests` and either parses `diff_text` or runs read-only `git diff --unified=0 HEAD`.
3. **Write only inside `<repo_root>/.blastradius/`:** persist calibration aggregates exclusively in `<repo_root>/.blastradius/calibration.json` via atomic temp-file + `os.replace` (`cache._atomic_write_text`), preserving `.blastradius/.gitignore` (`*`). On `OSError` / read-only filesystem, continue in memory and return a `warnings` entry without crashing.
4. **Zero timestamps, host paths, or non-determinism:** `calibration.json` and every JSON response must omit timestamps, absolute paths, and OS-specific values; sort all lists and dict keys via `canonicalize_dict`, apply `DEFAULT_CAP = 50` after sorting, and always include `truncated: bool`.
5. **Backward compatibility with `v0.1`–`v0.4`:** default `assess_change_risk(..., calibrated=False)` preserves exact `v0.4.0` weights (`[35, 20, 15, 20, 10]`); `v0.5` calibration activates only when `calibrated=True` AND `runs_count >= 5`.
6. **Strict typing & lint:** `mypy` (`disallow_untyped_defs = true`), `ruff` (`line-length <= 99`), `stderr`-only logging (`stdout` untouched).

---

#### Step 1: Bump Version & Add Calibration Store (`pyproject.toml`, `__init__.py`, `cache.py`)

1. **`pyproject.toml` (line 7):** change `version = "0.4.0"` -> `version = "0.5.0"`.
2. **`src/blastradius/__init__.py` (line 3):** change `__version__ = "0.4.0"` -> `__version__ = "0.5.0"`.
3. **`src/blastradius/cache.py`:**
   - Keep `_CACHE_VERSION = 4` for `cache.json` (`FileFacts` does not change in `v0.5.0`).
   - Add calibration constants and deterministic default factory:
     ```python
     _CALIBRATION_FILE_NAME = "calibration.json"
     _CALIBRATION_VERSION = 1

     FACTOR_NAMES: tuple[str, ...] = (
         "blast_radius",
         "entry_exposure",
         "hidden_contracts",
         "static_uncertainty",
         "test_coverage",
     )


     def default_calibration_data() -> dict[str, Any]:
         """Return empty timestamp-free calibration store."""
         return {
             "_version": _CALIBRATION_VERSION,
             "confidence_stats": {
                 "direct": {"confirmed_hits": 0, "predicted_count": 0},
                 "name-match-only": {"confirmed_hits": 0, "predicted_count": 0},
                 "via-import": {"confirmed_hits": 0, "predicted_count": 0},
             },
             "factor_stats": {
                 name: {"runs_with_breakage": 0, "triggered_runs": 0}
                 for name in FACTOR_NAMES
             },
             "runs_count": 0,
         }
     ```
   - Add `load_calibration(repo_root: Path) -> tuple[dict[str, Any], list[str]]`:
     - Reads `<repo_root>/.blastradius/calibration.json` with `utf-8`.
     - If missing: returns `(default_calibration_data(), [])`.
     - If JSON is malformed, non-dict, or `_version != _CALIBRATION_VERSION`, logs to `sys.stderr`, returns `(default_calibration_data(), [warning_msg])`.
     - Validates/normalizes missing keys in `factor_stats` / `confidence_stats` using `default_calibration_data()`.
   - Add `save_calibration(repo_root: Path, data: dict[str, Any]) -> bool`:
     - Reuses the exact `.blastradius/` directory + `.gitignore` (`*`) creation pattern and `_atomic_write_text(cal_path, json.dumps(data, indent=2, sort_keys=True) + "\n")` from `save_cache`.
     - Returns `True` on success, `False` (printing a warning to `sys.stderr`) on `OSError`.
     - Factor the shared directory + `.gitignore` preparation into a small helper `_ensure_cache_dir(repo_root: Path) -> Path` so `save_cache` and `save_calibration` do not duplicate logic (`AGENTS.md` §1).

---

#### Step 2: Implement `src/blastradius/verify.py`

Create `src/blastradius/verify.py` with clean single-purpose helpers and dataclasses:

1. **Dataclasses:**
   ```python
   @dataclass(frozen=True)
   class DiffHunk:
       """Parsed modified/added line locations for a single repository file."""

       file: str
       lines: list[int]
       is_deleted: bool = False


   @dataclass(frozen=True)
   class TestOutcomeSummary:
       """Parsed test pass/fail results grouped by file and full test ID."""

       runner: str  # "pytest" | "vitest_or_jest" | "mixed" | "explicit" | "unknown"
       passed_files: list[str]
       failed_files: list[str]
       passed_tests: list[str]
       failed_tests: list[str]
       warnings: list[str]
   ```

2. **Unified Diff Parsing & Read-Only Git Diff (`parse_unified_diff`, `collect_git_diff`):**
   - Regexes:
     - `_DIFF_PLUS_RE = re.compile(r"^\+\+\+\s+(?:b/)?(?P<path>.+)$")`
     - `_DIFF_HUNK_RE = re.compile(r"^@@\s+-\d+(?:,\d+)?\s+\+(?P<start>\d+)(?:,(?P<count>\d+))?\s+@@")`
   - `parse_unified_diff(diff_text: str, repo_root: Path) -> tuple[list[DiffHunk], list[str]]`:
     - Normalize `\r\n` / `\r` -> `\n`.
     - Track `current_file: str | None = None`; skip `/dev/null` (mark deleted if `--- a/...` preceded `+++ /dev/null`—actually record deletion on `--- a/...` when `+++ /dev/null` appears so deleted files are not silently lost, or validate containment!).
     - When `+++ b/<raw>` appears: validate path via `resolve_contained_path(raw.strip(), repo_root)` (from `blastradius.blast`) and store POSIX relative path `resolved.relative_to(repo_root.resolve()).as_posix()`. On `ValueError`/`OSError`, set `current_file = None` and append `"skipping diff path outside repo_root: ..."` warning (no host path).
     - On `@@ ... +start[,count] @@` while `current_file` is active:
       - If `count == 0` (pure deletion): append `max(1, start)` so `find_definitions_at_lines` maps the enclosing function around that line.
       - Else (`count >= 1`): append `list(range(start, start + count))` (capped per hunk only if absurdly huge? No, keep exact lines; sorting/deduping per file).
     - Aggregate lines per file into sorted `list[DiffHunk]`.
   - `collect_git_diff(repo_root: Path) -> tuple[str, list[str]]`:
     - Find `git_bin = shutil.which("git")`; if `None`, return `("", ["git executable not found; provide diff_text explicitly"])`.
     - Run `subprocess.run([git_bin, "-C", str(repo_root), "diff", "--unified=0", "HEAD"], capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=10, check=False)`.
     - If `returncode != 0` (e.g., unborn `HEAD` or not a git repository), fall back once to `git diff --unified=0` (`--cached` + working tree); if still non-zero, return `("", [f"git diff unavailable (exit {proc.returncode}); provide diff_text explicitly"])`.

3. **Test Output Parser (`parse_test_output`):**
   - Regexes for **pytest**:
     - `_PYTEST_STATUS_RE = re.compile(r"^(?P<status>PASSED|FAILED|ERROR)\s+(?P<nodeid>[^\s:]+\.py(?:::[^\s]+)*)")`
     - `_PYTEST_FAIL_SHORT_RE = re.compile(r"^FAILED\s+(?P<nodeid>[^\s:]+\.py(?:::[^\s]+)*)")`
     - `_PYTEST_COLLECT_ERR_RE = re.compile(r"^ERROR\s+(?:collecting\s+)?(?P<path>[^\s:]+\.py)")`
   - Regexes for **vitest / jest**:
     - `_JS_TEST_STATUS_RE = re.compile(r"^\s*(?P<status>PASS|FAIL|✓|×)\s+(?P<path>[^\s]+\.(?:[cm]?[jt]sx?))(?:\s|$)")`
   - Normalize any matched raw file path through `resolve_contained_path(raw_path, repo_root)` -> POSIX relative path; ignore uncontained paths with warning.
   - Also merge optional explicit `failed_tests: list[str] | None` and `passed_tests: list[str] | None` inputs (accepting either `"tests/test_a.py"` or `"tests/test_a.py::test_fn"` — extracting file prefix before `::` and normalizing through `resolve_contained_path`).
   - Return sorted, deduplicated `TestOutcomeSummary`.

4. **Calibration Math (`compute_calibration_weights`, `update_calibration_store`):**
   - Constants:
     ```python
     DEFAULT_FACTOR_MAX_POINTS: dict[str, int] = {
         "blast_radius": 35,
         "entry_exposure": 15,
         "hidden_contracts": 20,
         "static_uncertainty": 10,
         "test_coverage": 20,
     }
     MIN_CALIBRATION_RUNS = 5
     ```
   - `compute_calibration_weights(cal_data: dict[str, Any]) -> tuple[dict[str, int], bool]`:
     - Reads `runs_count = int(cal_data.get("runs_count", 0))`.
     - If `runs_count < MIN_CALIBRATION_RUNS`: returns `(dict(DEFAULT_FACTOR_MAX_POINTS), False)`.
     - Otherwise, for each factor in `FACTOR_NAMES`:
       - `trig = int(factor_stats[name]["triggered_runs"])`
       - `brk = int(factor_stats[name]["runs_with_breakage"])`
       - If `trig == 0`: `multiplier = 1.0`; else `rate = brk / trig`, `multiplier = min(1.5, max(0.5, 0.75 + 0.75 * rate))`.
       - `raw_weight = DEFAULT_FACTOR_MAX_POINTS[name] * multiplier`.
     - Normalize `raw_weight` entries to integer weights summing to **exact `100`** using largest-remainder apportionment (`floor(raw * 100 / total)` then distribute `100 - sum` one point at a time sorted by `(-remainder, factor_name)` for 100% deterministic tie-breaking). Clamp each factor minimum to `1`.
     - Return `(normalized_weights, True)`.
   - `update_calibration_store(cal_data: dict[str, Any], risk_result: dict[str, Any], hit_files: set[str], failed_test_files: set[str], all_affected: list[AffectedInfo]) -> dict[str, Any]`:
     - Increments `runs_count += 1`.
     - `had_breakage = len(failed_test_files) > 0`
     - For each factor dict in `risk_result["factors"]`:
       - If `int(factor["points"]) > 0`: increment `triggered_runs += 1`, and if `had_breakage` increment `runs_with_breakage += 1`.
     - For each `AffectedInfo` in `all_affected`:
       - Increment `confidence_stats[conf]["predicted_count"] += 1`.
       - If `a.file in hit_files` or `a.file in failed_test_files`: increment `confidence_stats[conf]["confirmed_hits"] += 1`.
     - Return updated `cal_data`.

5. **Main Verifier & Status Functions (`verify_edit_impact_result`, `get_calibration_status_result`):**
   - `verify_edit_impact_result(graph: BlastGraph, repo_root: Path, filepath: str | None = None, modified_lines: int | list[int] | str | None = None, diff_text: str | None = None, test_output: str = "", failed_tests: list[str] | None = None, passed_tests: list[str] | None = None, record_calibration: bool = False, cap: int = DEFAULT_CAP) -> dict[str, Any]`:
     - Validate `cap >= 1`.
     - Parse `diff_text` if provided (else `collect_git_diff(repo_root)` -> `parse_unified_diff`).
     - Determine target `(target_file, target_lines)`:
       - If `filepath` is given: normalize via `normalize_rel_filepath(filepath, repo_root)`; use `parse_modified_lines(modified_lines)` if given, else look up `diff_hunks` for `target_file` (or fall back to `1` with a warning if neither `modified_lines` nor diff hunk exists for `target_file`).
       - If `filepath` is `None`: require at least one non-test hunk in `diff_hunks` (or first hunk if only tests changed); use the first target file + its modified lines, and treat other changed files as actual downstream edits! (Better yet: if multiple non-test files changed in the diff and `filepath` is `None`, evaluate the primary/first edited file in `diff_hunks` OR union predictions across all edited source files? **Clear, simple rule:** iterate each `(h.file, h.lines)` for all non-test hunks in `diff_hunks` if `filepath is None` and merge predicted `affected_objs`, `test_files`, and `factors`, OR pick each hunk file in sorted order. Merging `affected_objs` and `test_files` across all source hunks when `filepath is None` makes zero arbitrary guesses and directly compares "everything changed in this diff" against "everything predicted downstream"!)
     - Compute predicted `affected_objs` and `test_files` using `_compute_blast_radius_full(...)` from `blastradius.blast` (and `assess_change_risk_result` when a single `(target_file, target_lines)` is targeted, or on the primary target).
     - Compare predictions against `actual_changed_files` (`{h.file for h in diff_hunks} - target_files`) and `actual_failed_files` (`set(test_summary.failed_files)`):
       - `predicted_affected_files = {a.file for a in affected_objs if not is_test_file(a.file)} - target_files`
       - `hit_files = sorted(predicted_affected_files & actual_changed_files)`
       - `missed_files = sorted(actual_changed_files - predicted_affected_files)`
       - `unmodified_predicted_files = sorted(predicted_affected_files - actual_changed_files)`
       - `predicted_test_file_set = {tf.file for tf in test_files}`
       - `predicted_test_hits = sorted(predicted_test_file_set & actual_failed_files)`
       - `missed_test_files = sorted(actual_failed_files - predicted_test_file_set)`
       - `passed_predicted_tests = sorted(predicted_test_file_set & set(test_summary.passed_files))`
     - Compute ratios cleanly (handling zero denominators -> `1.0` when both actual and predicted are empty? No: `None` or `0.0`—use `round(..., 4)` or `None` when denominator is `0` so metrics are never misleading! Specifically: `file_recall = round(len(hit_files) / len(actual_changed_files), 4) if actual_changed_files else None`, `file_precision = round(len(hit_files) / len(predicted_affected_files), 4) if predicted_affected_files else None`, `test_recall = round(len(predicted_test_hits) / len(actual_failed_files), 4) if actual_failed_files else None`).
     - Annotate missed items (`missed_diagnostics`):
       - For each file in `missed_files` or `missed_test_files`, classify `"reason": "not_statically_visible"` (if absent from uncapped static prediction) and include `"file"` and `"kind"` (`"source_file"` or `"test_file"`).
     - If `record_calibration=True`: load `calibration.json`, update via `update_calibration_store(...)`, save atomically via `save_calibration(repo_root, cal_data)` (appending warning on write failure).
     - Return deterministic dict capped at `cap` with `truncated: bool` and any merged `warnings`.
   - `get_calibration_status_result(repo_root: Path) -> dict[str, Any]`:
     - Calls `load_calibration(repo_root)` and `compute_calibration_weights(cal_data)`.
     - Computes `observed_breakage_rate` per factor and `hit_rate` per confidence tier.
     - Returns `{"active": active, "calibrated_weights": ..., "confidence_stats": ..., "default_weights": ..., "factor_stats": ..., "min_runs_required": MIN_CALIBRATION_RUNS, "runs_count": ..., "truncated": False}` (+ `warnings` if any).

---

#### Step 3: Wire Optional Calibrated Weights into `src/blastradius/risk.py`

1. Update `assess_change_risk_result` signature:
   ```python
   def assess_change_risk_result(
       file_path: str,
       modified_lines: int | list[int] | str,
       graph: BlastGraph,
       cap: int = DEFAULT_CAP,
       repo_root: Path | None = None,
       calibrated: bool = False,
   ) -> dict[str, Any]:
   ```
2. Default behavior (`calibrated=False`): **unchanged** from `v0.4.0` (exact same scores, factors, and schema; also set `"calibrated": False`).
3. When `calibrated=True`:
   - If `repo_root is None`: emit warning `"cannot load calibration without repo_root; using default weights"` and keep defaults.
   - Else load `(cal_data, cal_warnings) = load_calibration(repo_root)` and `(weights, active) = compute_calibration_weights(cal_data)`.
   - If `not active`: keep defaults, set `"calibrated": False`, append warning `f"calibration inactive: need at least {MIN_CALIBRATION_RUNS} verified runs (found {cal_data['runs_count']})"`.
   - If `active`: scale each factor's `points` proportionally to `weights[name]` (`min(weights[name], round(default_pts * weights[name] / DEFAULT_FACTOR_MAX_POINTS[name]))`), set `max_points = weights[name]`, recompute `risk_score = min(100, sum(...))` and `risk_level`, and set `"calibrated": True`.
4. Ensure `warnings` (if non-empty) are included cleanly in the returned dict and merged in `server.py`.

---

#### Step 4: Register MCP Tools in `src/blastradius/server.py`

1. Define `_CALIBRATION_WRITE_TOOL` alongside `_READ_ONLY_TOOL` (lines 51–62):
   - Same `ToolAnnotations.model_validate` pattern with `"readOnlyHint": False, "destructiveHint": False, "idempotentHint": False, "openWorldHint": False` (used only when `verify_edit_impact` can persist `.blastradius/calibration.json`).
2. Add synchronous helpers `run_verify_edit_impact(...)` and `run_get_calibration_status(...)` with `try ... except (ValueError, OSError)` structured error fallbacks:
   - `run_verify_edit_impact` error payload:
     ```python
     {
         "actual_changed_files": [],
         "actual_failed_files": [],
         "calibration_recorded": False,
         "error": str(exc),
         "file_precision": None,
         "file_recall": None,
         "hit_files": [],
         "missed_diagnostics": [],
         "missed_files": [],
         "missed_test_files": [],
         "passed_predicted_tests": [],
         "predicted_test_hits": [],
         "target_files": [],
         "test_recall": None,
         "truncated": False,
         "unmodified_predicted_files": [],
     }
     ```
   - `run_get_calibration_status` error payload:
     ```python
     {
         "active": False,
         "calibrated_weights": {},
         "confidence_stats": {},
         "default_weights": {},
         "error": str(exc),
         "factor_stats": {},
         "min_runs_required": 5,
         "runs_count": 0,
         "truncated": False,
     }
     ```
3. Register `@mcp.tool`:
   - `@mcp.tool(annotations=_CALIBRATION_WRITE_TOOL)` `async def verify_edit_impact(...)`
   - `@mcp.tool(annotations=_READ_ONLY_TOOL)` `async def get_calibration_status(repo_path: str | None = None, ctx: Context | None = None)`
   - Update `assess_change_risk` wrapper to accept optional `calibrated: bool = False` (default `False`).

---

#### Step 5: Update Docs & Install Check (`output-schema.md`, `limitations.md`, `SKILL.md`, `README.md`, `install_check.py`)

1. **`references/output-schema.md`:** Document full JSON schemas for `verify_edit_impact`, `get_calibration_status`, and the `"calibrated": bool` field on `assess_change_risk`.
2. **`references/limitations.md`:** Note that `verify_edit_impact` parses unified diffs and `pytest`/`vitest`/`jest` text outputs statically without executing arbitrary tests, and that missed breakages caused by runtime dispatch or external state are flagged as `not_statically_visible` rather than inferred dynamically.
3. **`SKILL.md`:** Add item 7 under `## When to Use These Tools` for post-edit verification (`verify_edit_impact`) and calibration inspection (`get_calibration_status`), keeping the YAML frontmatter `description` concise.
4. **`README.md`:** Document `verify_edit_impact` and `get_calibration_status` under `## MCP Tools`.
5. **`scripts/install_check.py`:** Add `"verify_edit_impact"` and `"get_calibration_status"` to `expected_tools` (line 94).

---

#### Step 6: Tests & Verification (`tests/test_verify_and_calibration.py`)

Create `tests/test_verify_and_calibration.py` covering every requirement and edge case:
1. **Unified diff parser & security containment:**
   - Parses added, modified, and deletion-only (`+start,0`) hunks across CRLF and LF diffs.
   - Rejects diff paths escaping `repo_root` (`+++ b/../../outside.py`) with a warning and zero host path leakage.
2. **Read-only `git diff` integration:**
   - Initialize a temporary git repo in `tmp_path`, commit baseline, edit two files, verify `verify_edit_impact` picks up the working-tree `git diff` cleanly without running any `git` write commands; also verify graceful warning on a non-git folder without `diff_text`.
3. **Test output parsing (`pytest` & `vitest`/`jest`):**
   - `FAILED tests/test_auth.py::test_login`, `PASSED ...`, and `FAIL src/App.test.tsx` / `PASS src/Util.test.ts` resolve cleanly and detect both predicted hits and missed dynamic failures (`missed_test_files`, `test_recall`).
4. **Precision / recall & missed-breakage diagnostics:**
   - Verify exact `hit_files`, `missed_files`, `unmodified_predicted_files`, `file_recall`, `file_precision`, `test_recall`, and `"not_statically_visible"` reasons in `missed_diagnostics`.
5. **Calibration storage & weight normalization:**
   - Verify `<repo_root>/.blastradius/calibration.json` contains `_version == 1`, zero timestamps, and `.blastradius/.gitignore` (`*`).
   - Verify `runs_count < 5` keeps default weights (`active: False`) and `assess_change_risk(..., calibrated=True)` emits the inactive warning while preserving default scores.
   - Record 5+ verifications with breakage signals -> verify `active: True`, `sum(calibrated_weights.values()) == 100`, every weight stays inside `[0.5x, 1.5x]` of default, `assess_change_risk(..., calibrated=True)` reflects adjusted weights while `calibrated=False` preserves `v0.4.0` scores.
   - Verify atomic write failure / read-only mock falls back cleanly with a warning.
6. **Determinism, truncation (`cap`), zero `stdout`, & MCP wiring:**
   - Byte-identical JSON on repeated calls, `truncated: True` when `cap=1` on multiple hit/missed items, structured error on invalid `filepath`/`cap=0`, zero `stdout` via `_run_coro_sync` (`no asyncio.run`), and tool registration check.
7. **Final verification command sequence:**
   - `pytest -q`
   - `ruff check --no-cache .`
   - `mypy --cache-dir=$env:TEMP\mypy_cache src`
   - `python evals/run_evals.py`
   - `python scripts/install_check.py --stdio`

---

### Post-v0.5 Milestone (High-Level Gate)

- **v0.5+ Evaluation & Benchmarks:** extend `benchmarks/run.py` to log real precision/recall across multi-file edit sessions on pinned repos and publish observed calibration deltas in `benchmarks/results/` before making any accuracy claims in `README.md`.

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

## 13. Immediate next steps (historical `v0.5.0` gate)

1. **Verify `v0.5.0` CI & release tags:** confirm 6/6 GitHub Actions CI jobs pass on the `v0.5.0` push, tag `v0.5.0` (and `v0.3.0`/`v0.4.0` if desired), and publish GitHub Releases.
2. **Run post-edit benchmark calibration (`v0.5+`):** extend `benchmarks/run.py` to record real precision/recall across multi-file edit sessions on pinned repos and publish results under `benchmarks/results/`.
3. *(Optional, once Codex/API quota is available)* Run `benchmarks/run.py --mode agent --runs 3 --workers 3`, commit raw `agent_eval.json`, and update `README.md`.

---

## 14. Completed `v0.6.0 -> v1.0.0` Milestones

### `v0.6.0` — Core Graph Correctness & FastAPI / Pydantic Extraction
- Replaced naive state-merging reverse BFS in `src/blastradius/graph.py` with Pareto-optimal `(depth, confidence)` traversal tracking exact winning `TraversalRecord` paths, `min_depth`, `best_confidence`, bounded transparent hops (`max_transparent_hops = 6` for `re_export`/`depends_factory`), and cross-stack `api_contract` edges.
- Added Last-Known-Good (`LKG`) cache preservation in `src/blastradius/cache.py`, `src/blastradius/indexer.py`, `src/blastradius/ts_parser.py`, and `src/blastradius/server.py` (`parse_status="parse_error_stale"` without overwriting valid hashes on syntax errors; surfaced via `stale_files`).
- Implemented collision-free lexical `<locals>` scope IDs in Python and TS/TSX (`React.memo`/`forwardRef` unwrapping, `<module>.default`, TS overload merging) plus modular `src/blastradius/extractors/fastapi_pydantic.py`, `fastapi_helpers.py`, and `fastapi_resolver.py`. Multi-level nested router chains (`app -> /api -> /b -> /c`), inherited router-level `dependencies=[Depends(...)]`, cross-module factory closures (`deps.require_role.<locals>.checker`), and dynamic unresolvable factory warnings (`unresolved_depends_factory` blind spot + `name-match-only` fallback) are **completed in v1.0.0** and covered in `tests/test_v06_graph_and_fastapi.py`.

### `v0.7.0` — Next.js / React, Blind Spots, Diff Containment & 5-Tool Consolidation
- Consolidated 9 MCP tools into 5 (`get_blast_radius`, `get_symbol_context`, `verify_edit_impact`, `trace_error`, `get_architecture_view`), reducing schema overhead by `-27.35%` (`3,663 chars` / `964` est. tokens vs. `5,040 chars` / `1,327` est. tokens).
- Added `src/blastradius/extractors/nextjs_react.py`, `nextjs_helpers.py`, `nextjs_resolver.py`, and `blind_spots.py` (App Router layouts/middleware/routes, `"use client"` -> server-only boundary violations, `Component#prop` JSX edges, `axios.create` baseURL + monorepo `tsconfig.json` resolution, `next.config.*` rewrites, `jest.mock`/`vi.mock`, dynamic `getattr`/`import()`/`any`/spread/unresolved-`Depends` blind spots).
- Added change-type depth routing, AST `edit_scope`, 2-tier token-packed hubs (`max_tokens=3500`), per-PID pre-edit session snapshots, `verify_checks.py` + `verify_typecheck.py` diff containment + AST-diff change reconciliation + optional `basedpyright`/`pyright`/`tsc` runner, and `view="calibration"`.

### `v0.8.0` — Git Co-Change, Passive Coverage, Hook Guard & Zero-Friction CLI
- Added time-decayed code-only Git co-change mining (`src/blastradius/git_cochange.py`) with bulk commit (`>25` files) and decay thresholds (`co_occurrences >= 3`, `P(B|A) >= 0.55`).
- Added symbol-keyed passive coverage readers (`src/blastradius/coverage_map.py`, `src/blastradius/coverage_parsers.py`) for `.coverage` SQLite bitsets and JS V8/Istanbul JSON with stale `mtime`/`sha256` eviction and symbol deletion pruning.
- Added stdlib-only Claude `PreToolUse` guard (`src/blastradius/hooks/claude_pre_edit.py`) and onboarding CLI (`src/blastradius/cli.py`: `serve`, `init`, `doctor`).

### `v1.0.0` — Full-Stack RBAC Proof & Reproducible Benchmarks
- Added the 26-file full-stack FastAPI + Pydantic + Next.js RBAC monorepo fixture (`tests/fixtures/fullstack_rbac_repo/`) and upgraded `benchmarks/run.py` / `benchmarks/eval_modes.py` with `--suite fullstack` and pinned 9-commit read-only `--mode git-replay` (`benchmarks/results/fullstack_eval.json`, `benchmarks/results/git_replay_eval.json`).

---

## 15. Post-v1.0.0 Execution Roadmap (`v1.0.1` -> `v1.1.0`)

Every step separates **proving the system** from **shipping it** and isolates work on a dedicated branch so `main` (`v1.0.0`) remains green.

### Stage 1 — Clean Git Isolation & Hardening (`release/v1.0.1`)
**Goal:** Lock down all uncommitted hardening and full-stack agent harness changes cleanly on a release branch before running live benchmarks.

- **Sub-plan 1A: Branch & Core Hardening Commit**
  - **Deliverables:** Create `release/v1.0.1` off `main`; commit `src/blastradius/verify_typecheck.py`, `plan.md`, `tests/test_v06_graph_and_fastapi.py`, and `tests/test_v07_nextjs_and_verifier.py` (sole author, zero stray files).
  - **Exit Criteria:** Clean partial commit; no code outside scope.
- **Sub-plan 1B: Benchmark Harness Commit & Full Gate**
  - **Deliverables:** Fix two pre-smoke harness issues in `benchmarks/run.py` & `benchmarks/fullstack_agent.py` if approved (use `sys.executable` + `startup_timeout_sec=30` + `required=true` in `_build_codex_cmd`, and update `_TOOL_REMINDER` to reference `get_symbol_context` instead of removed `get_symbol_callers`); commit `benchmarks/fullstack_agent.py`, `benchmarks/run.py`, `benchmarks/tasks/tasks_fullstack.json`, and `tests/test_v10_fullstack_benchmark.py`.
  - **Exit Criteria:** `git status` clean; `pytest -q` (`100 passed, 3 skipped`), `mypy src/blastradius`, `ruff check src tests benchmarks scripts evals`, and 6/6 CI matrix green on PR.

### Stage 2 — Live Full-Stack Agent A/B Proof (`benchmarks/results/agent_ab_eval.json`)
**Goal:** Measure real Codex CLI (`without_tools` vs. `with_tools`) net tokens, turns, pass rate, wrong-file edits, and line-level `out_of_scope_lines` on `fullstack_rbac_repo`.

- **Sub-plan 2A: 1-Task Smoke Verification (`fs-ts-theme-icon-btn`)**
  - **Deliverables:** Run 1 task (`--suite fullstack --mode agent --task-ids fs-ts-theme-icon-btn --runs 1 --out ...agent_ab_smoke.json`) in an isolated temp copy.
  - **Exit Criteria:** `with_tools` trial connects to BlastRadius MCP (`mcp_tool_calls >= 1`, no silent MCP startup fallback); JSON schema validates cleanly.
- **Sub-plan 2B: Full 5-Task Live A/B Suite**
  - **Deliverables:** Run all 5 tasks in `benchmarks/tasks/tasks_fullstack.json` that define `agent_prompt` (`fs-py-get-current-user`, `fs-py-require-role`, `fs-py-token-payload`, `fs-contract-read-me`, `fs-ts-theme-icon-btn`); commit exact unedited raw output to `benchmarks/results/agent_ab_eval.json` (plus any harness notes, reporting honest trade-offs per task).
  - **Exit Criteria:** `benchmarks/results/agent_ab_eval.json` committed with per-task & summary turns, net tokens, pass rate, `wrong_edit_count`, and `median_out_of_scope_lines`.

### Stage 3 — `v1.0.1` Package Polish & Trusted PyPI Release
**Goal:** Publish `blastradius-skill==1.0.1` via GitHub Actions OIDC Trusted Publishing and verify zero-friction `uvx` install.

- **Sub-plan 3A: Docs, Version Bump & Wheel Verification**
  - **Deliverables:** Document observed 5-task A/B metrics honestly in `README.md` (strictly citing `benchmarks/results/agent_ab_eval.json`, repo, task count, run count); bump `version = "1.0.1"` in `pyproject.toml` and `__version__ = "1.0.1"` in `src/blastradius/__init__.py` (keep `blastradius` & `blastradius-skill` entry points unchanged); verify wheel & sdist install in a fresh isolated venv (`install_check.py --stdio`).
  - **Exit Criteria:** Clean local build + clean-venv smoke pass + `ruff` / `mypy` / `pytest` green.
- **Sub-plan 3B: Trusted Publishing Workflow (`.github/workflows/publish.yml`)**
  - **Deliverables:** Two-job release workflow on `v*` tags: `build` (`uv build` -> upload `dist/` artifact with zero publish permissions) and `publish` (`permissions: id-token: write`, `environment: pypi`, `uv publish --trusted-publishing always`). Rehearse against TestPyPI / clean wheel install first.
  - **Exit Criteria:** Dry-run/TestPyPI rehearsal passes cleanly before tagging `v1.0.1`.
- **Sub-plan 3C: Merge, Tag `v1.0.1` & Live `uvx` / IDE Smoke**
  - **Deliverables:** Merge `release/v1.0.1` -> `main`, watch all 6 CI jobs pass, push tag `v1.0.1`, confirm `publish.yml` uploads to PyPI, then verify `uvx blastradius-skill doctor` in a fresh temp directory and test `blastradius init` in a live IDE session.
  - **Exit Criteria:** `uvx blastradius-skill doctor` returns `[OK]` on clean PATH and GitHub Release `v1.0.1` is published.

### Stage 4 — `v1.1.0` High-Leverage Accuracy Upgrades (`feat/v1.1-contracts`)
**Goal:** Close real recall/precision gaps shown in benchmarks while preserving 5-tool schema backwards compatibility (`_CACHE_VERSION` bumped on any `FileFacts` schema change; <400 lines per new extractor module).

- **Sub-plan 4A: SQLAlchemy / Alembic + Prisma / Drizzle `db_table` Contracts**
  - **Deliverables:** New extractor `src/blastradius/extractors/sqlalchemy_prisma.py` (+ resolver wiring) emitting `db_table` hidden contracts in `BlastGraph.get_hidden_contracts`; bump `_CACHE_VERSION` in `cache.py`; unit & fixture tests.
  - **Exit Criteria:** All existing tests pass + new `db_table` coupling tests pass with deterministic sorting.
- **Sub-plan 4B: Dataclass / TypedDict Additive vs. Breaking Precision Fix**
  - **Deliverables:** Refine field/attribute access vs. constructor call matching and additive-default classification (`risk.py`, `resolver.py`, `verify_checks.py`) to improve hub-commit precision (such as `FileFacts`) without dropping true callers.
  - **Exit Criteria:** Improved F1 on `benchmarks/results/git_replay_eval.json` and zero regression on `benchmarks/results/fullstack_eval.json`.
- **Sub-plan 4C: Next.js Server Actions (`"use server"`) Extractor**
  - **Deliverables:** New extractor module `src/blastradius/extractors/nextjs_server_actions.py` linking `"use server"` functions and form/client invocations across App Router files + unit tests.
  - **Exit Criteria:** Clean `pytest`, `mypy src/blastradius`, `ruff check`, and 6/6 CI matrix pass before merging `v1.1.0`.
