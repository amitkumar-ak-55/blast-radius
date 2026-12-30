"""Phase 4 tests: bounded TS const propagation and useSWR/custom-fetcher consumers."""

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


def test_ts_const_propagation_into_useswr_and_method_0fp(tmp_path: Path) -> None:
    """Propagate consts into useSWR/useSWRImmutable while keeping POST/DELETE 0 FP."""
    repo = tmp_path / "swr_repo"
    _write(repo / "backend/__init__.py", "")
    _write(
        repo / "backend/api.py",
        (
            "from fastapi import APIRouter\n"
            'router = APIRouter(prefix="/manage/admin/discord-bot")\n'
            '@router.get("/config")\n'
            "def get_config():\n    return {}\n"
            '@router.post("/config")\n'
            "def save_config():\n    return {}\n"
            '@router.delete("/config")\n'
            "def delete_config():\n    return {}\n"
        ),
    )
    _write(
        repo / "web/next.config.js",
        (
            "module.exports = { async rewrites() {\n"
            "  return [{ source: '/api/:path*', destination: '/:path*' }];\n"
            "} };\n"
        ),
    )
    _write(
        repo / "web/src/app/discord/lib.ts",
        (
            'export const BASE_URL = "/api/manage/admin/discord-bot";\n'
            "export async function loadCfg() { return fetch(`${BASE_URL}/config`); }\n"
            "export async function saveCfg() {\n"
            '  return fetch(`${BASE_URL}/config`, { method: "POST" });\n'
            "}\n"
            "export async function delCfg() {\n"
            '  return fetch(`${BASE_URL}/config`, { method: "DELETE" });\n'
            "}\n"
        ),
    )
    _write(
        repo / "web/src/app/discord/hooks.ts",
        (
            'import useSWR from "swr";\n'
            'import useSWRImmutable from "swr/immutable";\n'
            'import { BASE_URL } from "./lib";\n'
            "const botConfigFetcher = (u: string) => fetch(u).then((r) => r.json());\n"
            "export function useDiscordBotConfig(enabled: boolean) {\n"
            "  const step1 = `${BASE_URL}`;\n"
            "  const url = `${step1}/config`;\n"
            "  const a = useSWR<unknown | null>(url, botConfigFetcher);\n"
            "  const b = useSWRImmutable(enabled ? [url, 1] : null, botConfigFetcher);\n"
            "  return { a, b };\n"
            "}\n"
        ),
    )
    _git_init_and_commit(repo)

    # Rename GET /config -> GET /config-v2 (keeping POST/DELETE /config intact)
    _write(
        repo / "backend/api.py",
        (
            "from fastapi import APIRouter\n"
            'router = APIRouter(prefix="/manage/admin/discord-bot")\n'
            '@router.get("/config-v2")\n'
            "def get_config():\n    return {}\n"
            '@router.post("/config")\n'
            "def save_config():\n    return {}\n"
            '@router.delete("/config")\n'
            "def delete_config():\n    return {}\n"
        ),
    )
    res = run_repo_contract_checks(repo)
    assert res["overall_status"] == "confirmed_break"
    breaks = [f for f in res["findings"] if f["status"] == "confirmed_break"]
    sites = {(f["file"], f["line"]) for f in breaks}
    # lib.ts:2 (GET) + hooks.ts:8 (useSWR) + hooks.ts:9 (useSWRImmutable); 0 FP on POST/DELETE
    assert sites == {
        ("web/src/app/discord/lib.ts", 2),
        ("web/src/app/discord/hooks.ts", 8),
        ("web/src/app/discord/hooks.ts", 9),
    }

    # Repair both lib.ts and hooks.ts -> 0 breaks
    _write(
        repo / "web/src/app/discord/lib.ts",
        (
            'export const BASE_URL = "/api/manage/admin/discord-bot";\n'
            "export async function loadCfg() { return fetch(`${BASE_URL}/config-v2`); }\n"
            "export async function saveCfg() {\n"
            '  return fetch(`${BASE_URL}/config`, { method: "POST" });\n'
            "}\n"
            "export async function delCfg() {\n"
            '  return fetch(`${BASE_URL}/config`, { method: "DELETE" });\n'
            "}\n"
        ),
    )
    _write(
        repo / "web/src/app/discord/hooks.ts",
        (
            'import useSWR from "swr";\n'
            'import useSWRImmutable from "swr/immutable";\n'
            'import { BASE_URL } from "./lib";\n'
            "const botConfigFetcher = (u: string) => fetch(u).then((r) => r.json());\n"
            "export function useDiscordBotConfig(enabled: boolean) {\n"
            "  const step1 = `${BASE_URL}`;\n"
            "  const url = `${step1}/config-v2`;\n"
            "  const a = useSWR<unknown | null>(url, botConfigFetcher);\n"
            "  const b = useSWRImmutable(enabled ? [url, 1] : null, botConfigFetcher);\n"
            "  return { a, b };\n"
            "}\n"
        ),
    )
    repaired = run_repo_contract_checks(repo)
    assert [f for f in repaired["findings"] if f["status"] == "confirmed_break"] == []
