"""Phase 3 tests: TS/JS function signature contracts and multi-hop barrel re-exports."""

from __future__ import annotations

import subprocess
from pathlib import Path

from blastradius.repo_contract_checks import run_repo_contract_checks


def _git_init_and_commit(repo: Path) -> None:
    subprocess.run(["git", "init"], cwd=str(repo), check=True, capture_output=True)
    subprocess.run(
        ["git", "config", "user.email", "test@example.com"],
        cwd=str(repo),
        check=True,
        capture_output=True,
    )
    subprocess.run(
        ["git", "config", "user.name", "Test"],
        cwd=str(repo),
        check=True,
        capture_output=True,
    )
    subprocess.run(["git", "add", "."], cwd=str(repo), check=True, capture_output=True)
    subprocess.run(
        ["git", "commit", "-m", "init"],
        cwd=str(repo),
        check=True,
        capture_output=True,
    )


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def test_ts_function_sig_direct_barrel_alias_and_tsconfig_paths(tmp_path: Path) -> None:
    """Catch required param addition across direct, export * barrel, and @/* tsconfig alias."""
    repo = tmp_path / "ts_fn_repo"
    _write(
        repo / "tsconfig.json",
        '{"compilerOptions": {"baseUrl": ".", "paths": {"@/*": ["src/*"]}}}\n',
    )
    _write(
        repo / "src/lib/billing/svc.ts",
        "export async function endTrial(): Promise<void> {}\n",
    )
    _write(repo / "src/lib/billing/index.ts", 'export * from "./svc";\n')
    _write(
        repo / "src/app/DirectView.tsx",
        (
            'import { endTrial } from "@/lib/billing/svc";\n'
            "export async function run() { await endTrial(); }\n"
        ),
    )
    _write(
        repo / "src/app/BarrelPage.tsx",
        (
            'import { endTrial } from "@/lib/billing";\n'
            "export async function load() { await endTrial(); }\n"
        ),
    )
    _git_init_and_commit(repo)

    _write(
        repo / "src/lib/billing/svc.ts",
        "export async function endTrial(confirmCode: string): Promise<void> {}\n",
    )
    res = run_repo_contract_checks(repo)
    assert res["overall_status"] == "confirmed_break"
    breaks = [f for f in res["findings"] if f["status"] == "confirmed_break"]
    sites = {(f["file"], f["line"], f["kind"]) for f in breaks}
    assert sites == {
        ("src/app/DirectView.tsx", 2, "ts_function_signature"),
        ("src/app/BarrelPage.tsx", 2, "ts_function_signature"),
    }

    # Repairing both consumers drops confirmed_break to 0.
    _write(
        repo / "src/app/DirectView.tsx",
        (
            'import { endTrial } from "@/lib/billing/svc";\n'
            'export async function run() { await endTrial("ok"); }\n'
        ),
    )
    _write(
        repo / "src/app/BarrelPage.tsx",
        (
            'import { endTrial } from "@/lib/billing";\n'
            'export async function load() { await endTrial("ok"); }\n'
        ),
    )
    repaired = run_repo_contract_checks(repo)
    assert [f for f in repaired["findings"] if f["status"] == "confirmed_break"] == []


def test_ts_arrow_spread_optional_overload_and_cycle_barrels_0fp(tmp_path: Path) -> None:
    """Handle arrow exports, cycle barrels, optional/default params, and spread/overload 0 FP."""
    repo = tmp_path / "ts_edge_repo"
    _write(
        repo / "src/svc.ts",
        (
            "export const sendNotice = (msg: string) => msg;\n"
            "export function flex(a: string): void;\n"
            "export function flex(a: string, b: number): void;\n"
            "export function flex(a: string, b?: number): void {}\n"
        ),
    )
    _write(repo / "src/barrel_a.ts", 'export * from "./barrel_b";\nexport * from "./svc";\n')
    _write(
        repo / "src/barrel_b.ts",
        'export * from "./barrel_a";\nexport { sendNotice as notify } from "./svc";\n',
    )
    _write(
        repo / "src/consumer.ts",
        (
            'import { notify, flex } from "./barrel_b";\n'
            'import * as svcNs from "./svc";\n'
            "export function useAll(args: [string]) {\n"
            '  notify("hi");\n'
            '  svcNs.sendNotice("hi");\n'
            "  notify(...args);\n"
            '  flex("a");\n'
            "  const shadowed = (x: string) => x;\n"
            '  shadowed("ok");\n'
            "}\n"
        ),
    )
    _git_init_and_commit(repo)

    # Add optional param + required param to sendNotice; keep flex overload valid.
    _write(
        repo / "src/svc.ts",
        (
            "export const sendNotice = (msg: string, channel: string, urgent?: boolean) => msg;\n"
            "export function flex(a: string): void;\n"
            "export function flex(a: string, b: number): void;\n"
            "export function flex(a: string, b?: number, c = 1): void {}\n"
        ),
    )
    res = run_repo_contract_checks(repo)
    breaks = [f for f in res["findings"] if f["status"] == "confirmed_break"]
    sites = {(f["file"], f["line"]) for f in breaks}
    # notify("hi") + svcNs.sendNotice("hi") caught; spread notify(...args) & flex("a") stay 0 FP
    assert sites == {("src/consumer.ts", 4), ("src/consumer.ts", 5)}
