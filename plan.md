# BlastRadius: Project Plan (v2.1)

BlastRadius is an installable agent skill backed by a local MCP server. Before a coding agent edits code, it asks BlastRadius what depends on that code, and gets back the files, call sites, and tests that must be checked. The agent then makes the change with that list in hand.

Published as an open-source GitHub repo that people install the way they install other skills.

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
- **Measure before claiming.** Every performance or effectiveness number published comes from a committed, reproducible benchmark.

---

## 3. Full scope (long-term)

The full project has three pillars, plus supporting architecture views and language coverage.

**Pillar 1: Know before you edit.** Given a symbol or a changed line, return every place it is used, with confidence labels. Covers Python and TypeScript.

**Pillar 2: Predict what will break.** Go beyond direct callers to hidden contracts, behavioral dependencies, and a risk score that explains why something is risky.

**Pillar 3: Verify what actually broke.** After an edit, compare predicted impact against the real test results and the files that changed. Use the comparison to improve future predictions.

**Architecture views** derived from the same graph:
- Entry points (nodes with no inbound calls, or route decorators)
- Core modules (ranked by how many modules depend on them)
- Shared utilities (high fan-in functions)
- Critical paths (depends on the definition of "critical," to be decided)
- Module boundaries (edges that cross package or directory lines)
- Circular dependencies (strongly connected components in the import graph)
- Architectural layers (inferred from import direction, with optional user configuration)

**Frontend stack traces** via `trace_error`: maps a pasted stack trace to file and line, returns the enclosing function, and lists its direct callers.

**Languages:** Python and TypeScript (including TSX).

---

## 4. Initial scope (v0.1)

v0.1 is deliberately narrow. It proves pillar 1 on Python and ships as a usable skill + MCP bundle.

**In scope:**
- **Language:** Python only.
- **Tools:**
  - `get_symbol_callers(symbol_name, scope="repo", repo_path=None)`: call sites with file, line, enclosing function, and a short snippet. Accepts `module.Class.method` or a bare name. Ambiguous bare names return all matches, grouped by resolved definition.
  - `get_blast_radius(filepath, modified_lines, repo_path=None)`: maps planned or modified lines (accepting single lines, integer lists like `[42, 43]`, or ranges like `"42-50"`) to enclosing definitions, walks the reverse call and import graph transitively, and returns downstream files, affected functions, and test files that reference affected symbols. Every result carries a confidence tag.
  - `get_type_definition(symbol, repo_path=None)`: signature, first docstring line, and annotated types for a function, method, or class, without the body.
- **Confidence tags:** `direct`, `via-import`, `name-match-only`.
- **Output contract:** stable JSON schema on every tool, a `truncated` flag, and a default cap of 50 items so the tool never floods the context window. Results are deterministically sorted by confidence (`direct` -> `via-import` -> `name-match-only`), then file path and line number, *before* truncation so low-confidence matches never push high-confidence callers past the cap.
- **Graph & cache:** local per-file AST facts cached to `.blastradius/` keyed by file content hash, with in-memory resolved graphs keyed by repo root.
- **Server & distribution:** local MCP server over stdio packaged for `uvx` / `pip`, paired with a drop-in `.mcp.json` / plugin setup and `SKILL.md` so both skill instructions and live MCP tools install in under five minutes. No daemon, no hosting.
- **Skill:** `SKILL.md` with trigger instructions, guidance on reading confidence tags, and the completeness note.
- **Evals:** trigger evals and task evals on the fixture repo.
- **Benchmark:** 15 to 20 edit tasks across 2 or 3 pinned Python repos, run with and without the tools.
- **Publishing:** GitHub repo, MIT license, README, tag `v0.1.0`.

**Out of scope for v0.1:**
- TypeScript and TSX
- `trace_error`
- Architecture views
- Risk scoring and hidden-contract prediction (pillar 2)
- Verification against actual breakage (pillar 3)
- Explanation tools
- IDE integration
- Any hosted service
- Speed claims that have not been measured

**Definition of done for v0.1:** a stranger can install the skill and MCP server in under five minutes, point it at a Python repo, get a complete caller list for a proposed change with honest confidence labels, and see benchmark results that back up the claim.

---

## 5. Roadmap

**v0.1 (Python):** the three tools, the skill + MCP wrapper, the fixture repo, the benchmark, and the README with limitations.

**v0.2 (TypeScript and frontend):** TypeScript and TSX parsing via tree-sitter, JS and TS module resolution, and `trace_error`. This is the frontend case: a developer pastes a browser error, and the agent gets the relevant frames and their direct callers instead of the whole component.

**v0.3 (architecture views):** entry points, core modules, shared utilities, module boundaries, circular dependencies, and layers, all derived from the existing graph.

**v0.4 (prediction):** pillar 2. Hidden contracts, behavioral dependencies, and explainable risk scoring.

**v0.5 (verification):** pillar 3. Compare predictions with actual edits and test results.

Versions after v0.1 are sequenced by evidence: each one starts only after the previous version has real users and a measured benefit.

---

## 6. Design

### 6.1 Prior art

Graphify is the closest existing tool. It builds a graph-based index of a whole codebase (nodes and edges covering functions, classes, imports, and calls) and points the agent to the graph before grepping. BlastRadius differs in focus: Graphify is an architecture-navigation tool that summarizes how a system fits together, while BlastRadius answers the edit-time question of what breaks and which tests to run. The README states this difference directly. Other symbol-navigation and impact MCP servers (such as `blastradius-mcp` for cross-repo infra memory and `vk0dev/code-impact-mcp`) also exist, and a short survey of current options is part of Phase 0.

### 6.2 Parsing and graph build

For v0.1, Python's `ast` module is enough. Each file produces nodes for modules, classes, functions, and methods, each with a file path and line range (including decorator ranges so edits on `@decorator` lines still map to the decorated definition). Edges cover:
- definition containment
- imports (including `__init__.py` re-exports)
- calls (`self.method()` resolved within the class/base hierarchy when statically visible; arbitrary `obj.method()` emitted as `name-match-only` candidates grouped by candidate definition rather than dropped)
- inheritance

Each edge carries a confidence label (`direct`, `via-import`, `name-match-only`). Tree-sitter is added in v0.2 for TypeScript and TSX.

### 6.3 Storage and incremental updates

The index is stored under `.blastradius/` at the repo root (e.g., `.blastradius/graph.json`), keyed by each file's content hash. The cache directory is gitignored by default, with an opt-in to commit it for team sharing.

To avoid stale cross-file or transitive re-export bugs (such as `auth.py` -> `__init__.py` -> `routes.py`), `.blastradius/` stores **per-file parsed AST facts** (definitions, imports, raw call sites, line ranges) keyed by file hash:
1. On query, check file hashes against the cache.
2. Re-parse only files whose content hash changed (and drop deleted files).
3. Re-resolve cross-file edges for affected files and their reverse importers—falling back to full edge re-resolution over cached AST facts when a package `__init__.py` or re-export file changes.

Because parsing is incremental and edge resolution over cached summaries runs in memory, the graph stays both fast and accurate without stale transitive edges.

### 6.4 Query layer

- A name-to-node lookup for fast symbol resolution.
- A reverse adjacency map for caller queries.
- `get_blast_radius` accepts planned or modified lines (`[42]`, `[42, 43]`, or `"42-50"`), maps them to enclosing definitions using stored line ranges, then runs a reverse breadth-first walk over call and import edges. Results are deterministically sorted (`direct` -> `via-import` -> `name-match-only`, then path and line) before applying the 50-item truncation cap. The walk also collects test files that reference any affected symbol.

### 6.5 Runtime: local MCP server

BlastRadius runs as a local MCP server over stdio. The coding agent (Claude Code, Cursor, and others that support MCP) launches the process when a session needs it.

Because globally installed MCP servers may be launched from outside the target repository or reused across workspaces, the server resolves the repository root explicitly in this order:
1. Explicit `repo_path` argument on the tool call (if provided),
2. MCP client `roots` or `BLASTRADIUS_REPO_ROOT` environment variable,
3. Nearest `.git` / `pyproject.toml` walking upward from `cwd` (or target `filepath`).

Resolved in-memory graphs are cached per `repo_root`, checked against file hashes on each query for freshness, and return JSON. Nothing is hosted, and no code leaves the machine.

### 6.6 Agent adoption and installation

The graph is only useful if the agent has the tools wired up and remembers to call them:
- **Zero-friction install:** Installing a `SKILL.md` alone does not register a Python MCP server. The repo ships a `uvx`-runnable package entry point, a drop-in `.mcp.json` (and Claude Code plugin / install instructions), and `scripts/install_check.py` so a user can install both skill and server in under five minutes.
- **Behavioral rules in `SKILL.md`:** Instructs the agent to:
  - call `get_blast_radius` before editing any definition that other files use
  - call `get_symbol_callers` before changing a signature
  - treat `name-match-only` results as candidates to check, not as confirmed dependencies
  - skip the tool for small local changes such as renaming a variable inside one function
- **Optional enforcement:** An optional hook can enforce the pre-edit call in Claude Code.

### 6.7 Repository layout

```
blastradius/
├── SKILL.md                  # when to use each tool, how to read confidence tags, completeness note
├── .mcp.json                 # drop-in MCP server config (uvx / python -m) for instant client wiring
├── README.md                 # pitch, install (<5 min), quickstart, benchmarks, limitations, prior art
├── LICENSE                   # MIT
├── pyproject.toml            # distinct PyPI distribution name + console/uvx entry point
├── src/blastradius/
│   ├── server.py             # MCP server (FastMCP) exposing the three tools + repo_root resolution
│   ├── indexer.py            # walks the repo, parses with ast, builds per-file symbol/import/call facts
│   ├── resolver.py           # resolves imports, inheritance, and name references to definitions
│   ├── graph.py              # NetworkX directed graph: caller -> callee, module -> importer
│   ├── blast.py              # line-to-definition mapping, transitive closure, deterministic sort & cap
│   └── cache.py              # on-disk per-file AST fact cache keyed by file hash
├── references/
│   ├── limitations.md        # dynamic dispatch, getattr, decorators, monkeypatching, pytest fixtures
│   └── output-schema.md      # JSON schema for each tool (including line range formats & truncation)
├── scripts/
│   └── install_check.py      # verifies the server starts and indexes a test repo
├── tests/
│   ├── fixtures/mini_repo/   # small repo with known callers, for exact-match tests
│   └── test_*.py
├── evals/                    # skill-creator layout
│   └── <case-name>/
│       ├── prompt.md
│       ├── case.yaml
│       └── graders/
└── benchmarks/
    ├── tasks/                # 15 to 20 edit tasks across 2 or 3 pinned repos
    ├── run.py                # runs an agent with and without the tools, records turns and tokens
    └── results/              # raw JSON committed for every reported number
```

---

## 7. Evaluation

**Trigger evals** (does the skill fire?): about 20 prompts, half that should trigger and half that should not. Negatives are near-misses. "Rename a local variable in one function" should not trigger. "Change the return type of a function called from 12 files" should.

**Task evals** (does the output help?): 5 to 8 cases on the fixture repo, asserting exact caller lists, confidence ordering before truncation, and whether the agent called `get_blast_radius` before editing a shared definition.

**Benchmark** (does it help in practice?): the harness in `benchmarks/`. Runs each task with and without the tools, at least 3 runs per condition, recording turns, tokens, wall time, and test pass rate. Reports medians and spread, not just the best run. Counts wrong suggestions as well as right ones, since false positives can increase agent work.

---

## 8. Claims policy

- Only publish numbers that come from `benchmarks/results/`.
- Each published number states the repo, the task count, the run count, and the condition. Example: "Median agent turns on 18 edit tasks across 3 pinned repos: 9 without the tools, 6 with the tools (3 runs per task)."
- Remove any unmeasured figure from drafts. The earlier "62%" and "<45ms" figures are not used.
- Known limitations appear near the top of the README, not at the bottom.
- The README's completeness statement reads: "BlastRadius lists everything statically visible in the repo. It cannot see dynamic calls, string-based lookups, or reflection."

---

## 9. Build phases (v0.1)

**Phase 0: Setup and fixture (half a day to two days)**
- Choose an available PyPI package name (since `BlastRadius` and `blastradius-mcp` are already taken on PyPI) and initialize the GitHub repo, MIT license, `pyproject.toml`, `.mcp.json`, and `SKILL.md` stub.
- Write a fixture repo of about 8 modules with known callers (including `__init__.py` re-exports, class methods, and tests), and write the expected outputs to a file before writing any code.
- Survey existing symbol-navigation/impact MCP servers and Graphify. Write a short "how this differs" paragraph.

**Phase 1: Indexer and graph (about 1 week)**
- Walk the repo, parse with `ast`, record definitions with file and line ranges.
- Resolve calls and imports to definitions. Record unresolved attribute/name calls as `name-match-only` rather than guessing or dropping them.
- Build the NetworkX graph. Test against the fixture's expected output with exact matching.
- Add the per-file AST fact cache and edge re-resolution on file hash change.

**Phase 2: Tools (about 1 week)**
- Implement `get_symbol_callers`, `get_blast_radius`, and `get_type_definition` with explicit `repo_path` / workspace root resolution.
- Implement confidence tags, deterministic confidence-first sorting, the 50-item truncation cap, and the output schema.
- Test every tool's schema (including truncation, range inputs, and ambiguous names), not just the happy path.

**Phase 3: MCP server and skill (3 to 4 days)**
- Expose the tools through FastMCP over stdio and verify `.mcp.json` + `uvx` launch.
- Write `SKILL.md`: when to call each tool, how to read confidence tags, and the completeness note. Explain the reasons, not just the rules.
- Confirm the server works in Claude Code and Cursor, and that the skill triggers on the trigger evals.

**Phase 4: Benchmark (about 1 week)**
- Pick 2 or 3 pinned open-source Python repos of different sizes, each with a real test suite and a shared module.
- Write 15 to 20 realistic edit tasks, each with a test command that defines success.
- Run each task with and without the tools, at least 3 runs per condition. Commit the raw results.

**Phase 5: Docs and publish (3 to 4 days)**
- README: pitch, install in under five minutes (skill + MCP), before-and-after example, benchmark table, limitations, difference from Graphify.
- Tag `v0.1.0` with release notes linking to the benchmark results.
- Verify a fresh install on a clean machine or container before announcing.

**Phase 6: Get it used (ongoing)**
- Share in the Claude Code and Cursor communities with the benchmark results, not a pitch.
- Collect feedback from about 10 real users. Log every issue, and fix the top three before adding features.

Rough total for v0.1: 5 to 6 weeks at part-time pace.

---

## 10. Risks

- **Precision problems inflate results.** Too many false callers can make agents do more work. Mitigation: confidence tags, confidence-first sorting before truncation, and a benchmark that counts wrong suggestions.
- **Overclaiming.** Users will hit a dynamic call the tool missed. Mitigation: the completeness statement in the skill and the README, stated plainly.
- **Scope creep.** TypeScript, architecture views, and IDE work are tempting early. Mitigation: the out-of-scope list in Section 4 is a checklist, and anything outside it becomes an issue for a later version.
- **Competition.** Graphify and other symbol-navigation servers exist. Mitigation: the Phase 0 survey, and a README that names the difference: edit-time impact and test mapping.
- **Over-planning.** Mitigation: Phase 0 and Phase 1 start this week, and the first demo runs on the fixture repo.
- **Adoption.** An unused or unwired tool does nothing. Mitigation: strong trigger descriptions in `SKILL.md`, drop-in `.mcp.json` / `uvx` setup, and an optional Claude Code hook.

---

## 11. Decisions & open questions

1. **PyPI / package name (action required in Phase 0):** `BlastRadius` (Terraform D3 visualizer) and `blastradius-mcp` (cross-repo infra memory) already exist on PyPI, and `Aaaaarin/blast-radius` / `vk0dev/code-impact-mcp` exist on GitHub. Choose a distinct PyPI distribution name (e.g., `pyblastradius`, `blastradius-skill`, or `editradius`) before publishing `pyproject.toml` and `uvx` instructions.
2. **License:** MIT is confirmed as the default.
3. **Benchmark repos:** Choose 2 or 3 pinned Python repos with real test suites and clear shared modules (e.g., fast-running `pytest` libraries without heavy C extensions).
4. **Graphify compatibility:** Keep BlastRadius's own graph format for v0.1. Decide later whether to add an importer for Graphify's output.

---

## 12. Publishing (for the owner to run)

These steps need your GitHub account, so they are not automated. Adjust the repo/package name if needed based on Section 11.

```bash
mkdir blastradius && cd blastradius
git init -b main
# copy the files from this plan into the repo as they are built
git add . && git commit -m "Initial plan and scaffold"
gh repo create blastradius --public --source=. --push --description "Call-graph and blast-radius navigation skill for coding agents"
```

Before publishing a skill publicly, check the current install method for skill + MCP repositories and verify that a fresh install works on a clean machine or in a clean container.

---

## 13. Immediate next steps

1. Pick the available PyPI package name and complete the short prior-art survey (including Graphify).
2. Create the Phase 0 scaffold (`pyproject.toml`, `LICENSE`, `.mcp.json`, `SKILL.md` stub) and the `mini_repo` fixture with expected outputs.
3. Write the first indexer test, watch it fail, then make it pass.
4. Set a date for the first end-to-end demo on the fixture repo.
