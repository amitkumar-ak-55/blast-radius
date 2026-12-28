# Onyx release gauntlet

This runner validates a clean checkout at the pinned Onyx commit and writes atomic JSON checkpoints plus a Markdown report outside the repository by default. All seventeen gate IDs have executable adapters. A missing anchor, malformed subprocess output or timeout is recorded as a failure and never treated as a pass.

Gate 9 verifies every external call in `fixtures/gate9_consumers.json` against the pinned
source before constructing an independent Git fixture. Gates 4 and 9 require the same
consumer identities and validate the producer's own call separately. If the pinned
source changes, audit the full inventory before updating the manifest version.

Examples:

```text
python benchmarks/run_onyx_gauntlet.py --dry-run --all --onyx-source D:\path\to\onyx
python benchmarks/run_onyx_gauntlet.py --all --onyx-source D:\path\to\onyx
python benchmarks/run_onyx_gauntlet.py --gates 3,7,14,17 --onyx-source D:\path\to\onyx
python benchmarks/run_onyx_gauntlet.py --resume --all --onyx-source D:\path\to\onyx
python benchmarks/run_onyx_gauntlet.py --rerun-failed --all --onyx-source D:\path\to\onyx
```

The source checkout is never modified. Gate workspaces and reports are disposable. A checkpoint is accepted only when the production source, harness modules, manifest, pinned commit and Python runtime fingerprint match the current implementation. Gate dependencies are established automatically. `--resume` skips compatible completed passes, while `--rerun-failed` selects failed, timed-out or blocked gates. Selective runs report requested status separately from full certification status.

Gate 8 uses methodology `gate8-source-v3`: its denominator is the complete source-derived inventory of 412 HTTP-bound wrapper opportunities. Unresolved declarations and invocation sites remain candidates when transport evidence exists; direct fetch calls, hook-like names, and declaration-only records are classified separately. Unbound ordinary object methods are excluded. The historical 235–236 value is retained only as resolution-filtered comparison evidence. A PASS additionally requires source SHA-256, source-location, method, endpoint, confidence, provenance, and duplicate-free identity verification against the frozen inventory fingerprint.

The default source is `%TEMP%\br_v13_rc_fix\onyx`; pass `--onyx-source` to reuse another clean checkout. The default workspace and reports are under `%TEMP%\br_v13_release_work`. Frozen thresholds are cold <240s, warm and clean checks <5s, routine mutations <30s, configuration invalidation <=120s, MCP initialization <2s, tools/list <0.1s, and complete cache storage <=50 MiB.
