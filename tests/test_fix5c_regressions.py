"""Regression cases for Fix 5C containment, proxy scoping, and cache freshness."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from blastradius.extractors.nextjs_proxy import parse_app_router_catchall
from blastradius.snapshot_service import _collect_config_hashes, _digest_pairs, ensure_graph_state


def _write(repo: Path, rel: str, text: str) -> Path:
    path = repo / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def _git(repo: Path, *args: str) -> None:
    subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True)


def _init_repo(repo: Path) -> None:
    repo.mkdir(parents=True, exist_ok=True)
    _git(repo, "init", "-q")
    _git(repo, "config", "user.email", "ci@example.com")
    _git(repo, "config", "user.name", "CI")


def _clear_snapshot_caches() -> None:
    from blastradius import snapshot_service as snapshots

    snapshots._graph_cache.clear()
    snapshots._stat_cache.clear()
    snapshots._stale_files_cache.clear()
    snapshots._disk_entries_cache.clear()


def _proxy_rewrites(
    source: str, rel: str = "web/src/app/api/[...path]/route.ts"
) -> list[tuple[str, str]]:
    from blastradius.ts_parser import parse_ts_source

    facts = parse_ts_source(rel, source, source.splitlines())
    return [(rw.source, rw.destination) for rw in facts.next_rewrites]


# 1. Escaping symlink in repo_contract_checks -------------------------------


def test_contract_check_skips_escaping_symlink(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)
    _write(repo, "pyproject.toml", "[project]\nname = 'symlink_repo'\n")
    target = _write(repo, "a.py", "def helper(value):\n    return value\n")
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", "initial")

    secret = tmp_path / "secret.py"
    secret.write_text('OUTSIDE_MARKER = "fix5c-outside-secret"\n', encoding="utf-8")
    target.unlink()
    try:
        os.symlink(secret, target)
    except (OSError, NotImplementedError):
        pytest.skip("OS does not permit creating file symlinks")

    proc = subprocess.run(
        [sys.executable, "-m", "blastradius.cli", "check", "--repo", str(repo), "--json"],
        cwd=repo,
        capture_output=True,
        text=True,
        timeout=180,
    )
    assert proc.returncode == 0, proc.stderr
    assert "fix5c-outside-secret" not in proc.stdout
    assert json.loads(proc.stdout)["overall_status"] in {
        "compatible",
        "indeterminate",
        "not_applicable",
    }


def test_contract_check_containment_blocks_unresolved_symlink_target(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from blastradius.repo_contract_checks import run_repo_contract_checks

    repo = tmp_path / "repo"
    repo.mkdir()
    _write(repo, "pyproject.toml", "[project]\nname = 'containment_repo'\n")
    target = _write(repo, "a.py", "def helper(value):\n    return value\n")
    outside = tmp_path / "outside.py"
    outside.write_text('OUTSIDE_MARKER = "fix5c-outside-secret"\n', encoding="utf-8")

    real_resolve = Path.resolve
    external = outside

    def fake_resolve(self: Path, *args: object, **kwargs: object) -> Path:
        if self == target:
            return external
        return real_resolve(self, *args, **kwargs)

    reads: list[Path] = []
    real_read_text = Path.read_text

    def spy_read_text(self: Path, *args: object, **kwargs: object) -> str:
        reads.append(self)
        return real_read_text(self, *args, **kwargs)

    monkeypatch.setattr(Path, "resolve", fake_resolve)
    monkeypatch.setattr(Path, "read_text", spy_read_text)

    old = "def helper(value):\n    return value + 1\n"
    summary = run_repo_contract_checks(repo, persist_cache=False, baseline_sources={"a.py": old})

    assert target not in reads
    assert "fix5c-outside-secret" not in json.dumps(summary)


def test_snapshot_hash_rechecks_containment_before_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    target = _write(repo, "a.py", "def alpha(): pass\n")
    _write(repo, "web/src/app/api/[...path]/route.ts", "export function GET() {}\n")
    outside = tmp_path / "outside.py"
    outside.write_text("SECRET_EXTERNAL_SENTINEL = 1\n", encoding="utf-8")
    real_resolve = Path.resolve
    real_read_bytes = Path.read_bytes
    reads: list[Path] = []

    def fake_resolve(self: Path, *args: object, **kwargs: object) -> Path:
        return outside if self == target else real_resolve(self, *args, **kwargs)

    def spy_read_bytes(self: Path) -> bytes:
        if self == target or self == outside:
            reads.append(self)
        return real_read_bytes(self)

    monkeypatch.setattr(Path, "resolve", fake_resolve)
    monkeypatch.setattr(Path, "read_bytes", spy_read_bytes)
    ensure_graph_state(repo, persist_cache=False)
    assert reads == []


# 2. Python 3.10/3.11 junction fallback -------------------------------------


def test_git_and_walk_parent_containment_without_isjunction(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from blastradius.indexer import _iter_files_walk, iter_source_files

    repo = tmp_path / "repo"
    _init_repo(repo)
    _write(repo, "pyproject.toml", "[project]\nname = 'junction_repo'\n")
    _write(repo, "pkg/evil.py", "X = 1\n")
    _write(repo, "pkg/good.py", "Y = 2\n")
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", "initial")

    outside = tmp_path / "outside"
    outside.mkdir()
    real_resolve = Path.resolve

    def fake_resolve(self: Path, *args: object, **kwargs: object) -> Path:
        if self == repo / "pkg":
            return outside / "pkg"
        return real_resolve(self, *args, **kwargs)

    monkeypatch.delattr(os.path, "isjunction", raising=False)
    monkeypatch.setattr(Path, "resolve", fake_resolve)

    git_files = {p.relative_to(repo).as_posix() for p in iter_source_files(repo)}
    walk_files = {
        p.relative_to(repo).as_posix()
        for p in _iter_files_walk(repo, (".py",))
    }
    assert "pkg/evil.py" not in git_files
    assert "pkg/evil.py" not in walk_files


# 3. Proxy trailing path segment rejection ----------------------------------


def test_proxy_rejects_trailing_path_segments() -> None:
    assert parse_app_router_catchall("web/src/app/api/[...path]/route.ts") == ("/api", "path")
    header = (
        "export async function GET(req: Request, { params }: { params: { path: string[] } }) {\n"
        "  const BACKEND = process.env.SERVICE_BASE_URL || '';\n"
        "  return fetch(%s);\n"
        "}\n"
    )

    def rendered(url: str) -> list[tuple[str, str]]:
        return _proxy_rewrites(header % url)

    assert rendered('`${BACKEND}/${params.path.join("/")}/details`') == []
    assert rendered('`${BACKEND}/${params.path.join("/")}` + "/v2"') == []
    assert rendered('`${BACKEND}/` + params.path.join("/") + "/v2"') == []
    assert rendered('`${BACKEND}/${params.path.join("/")}`') == [("/api/:path*", "/:path*")]
    assert rendered('`${BACKEND}/${params.path.join("/")}?debug=1`') == [
        ("/api/:path*", "/:path*")
    ]
    assert rendered('`${BACKEND}/${params.path.join("/")}?${params.q}`') == [
        ("/api/:path*", "/:path*")
    ]
    assert rendered('`${BACKEND}/${params.path.join("/")}${params.q}`') == []


# 4. Exported-handler scoping ------------------------------------------------


def test_proxy_ignores_unused_helpers_and_cross_scope_bindings() -> None:
    unused = (
        "const BACKEND = process.env.SERVICE_BASE_URL;\n"
        'export async function GET() { return new Response("ok"); }\n'
        'function unusedHelper(params) { return fetch(`${BACKEND}/${params.path.join("/")}`); }\n'
    )
    assert _proxy_rewrites(unused) == []

    leak = (
        "const BACKEND = process.env.SERVICE_BASE_URL;\n"
        "export async function GET() { return fetch(url); }\n"
        "function unusedHelper(params) {\n"
        '  const url = `${BACKEND}/${params.path.join("/")}`;\n'
        "  return url;\n"
        "}\n"
    )
    assert _proxy_rewrites(leak) == []

    reachable = (
        "const BACKEND = process.env.SERVICE_BASE_URL;\n"
        "export async function GET(req, ctx) { return forwardRequest(ctx); }\n"
        "function forwardRequest(params) {\n"
        '  return fetch(`${BACKEND}/${params.path.join("/")}`);\n'
        "}\n"
    )
    assert _proxy_rewrites(reachable) == [("/api/:path*", "/:path*")]


# 5. Fresh-process nested Dockerfile & same-size utime parity ----------------


def test_nested_dockerfile_invalidates_resolved_snapshot_across_reload(tmp_path: Path) -> None:
    from blastradius.cache import load_resolved_snapshot
    from blastradius.snapshot_service import cached_graph_state

    repo = tmp_path / "repo"
    _write(repo, "pyproject.toml", "[project]\nname = 'docker_repo'\n")
    _write(repo, "services/orders/app.py", "def handler():\n    return 1\n")
    dockerfile = _write(repo, "services/orders/Dockerfile", "FROM python:3.12\nEXPOSE 8000\n")

    ensure_graph_state(repo)
    state = cached_graph_state(repo)
    assert state is not None
    facts_digest = _digest_pairs(state[2].items())
    old_config = _collect_config_hashes(repo)
    old_digest = _digest_pairs(old_config.items())
    assert load_resolved_snapshot(repo, facts_digest, old_digest) is not None

    dockerfile.write_text("FROM python:3.12\nEXPOSE 9000\n", encoding="utf-8")
    new_config = _collect_config_hashes(repo)
    new_digest = _digest_pairs(new_config.items())
    assert new_digest != old_digest
    # The on-disk snapshot still carries the pre-edit config digest, so a fresh
    # reader computing the current digest must reject it.
    assert load_resolved_snapshot(repo, facts_digest, new_digest) is None

    _clear_snapshot_caches()
    ensure_graph_state(repo)
    reloaded = cached_graph_state(repo)
    assert reloaded is not None
    assert reloaded[3] == new_config
    assert load_resolved_snapshot(repo, facts_digest, new_digest) is not None


def test_same_size_utime_edit_hits_neither_memory_nor_disk_cache(tmp_path: Path) -> None:
    from blastradius.snapshot_service import cached_graph_state

    repo = tmp_path / "repo"
    _write(repo, "pyproject.toml", "[project]\nname = 'utime_repo'\n")
    target = _write(repo, "target.py", "def aaa(): return 1\n")

    ensure_graph_state(repo)
    _clear_snapshot_caches()
    ensure_graph_state(repo)

    before = target.stat()
    target.write_text("def bbb(): return 1\n", encoding="utf-8")
    os.utime(target, ns=(before.st_atime_ns, before.st_mtime_ns))
    _clear_snapshot_caches()
    ensure_graph_state(repo)
    state = cached_graph_state(repo)
    assert state is not None
    assert state[1]["target.py"].definitions[0].name == "bbb"

    before = target.stat()
    target.write_text("def ccc(): return 1\n", encoding="utf-8")
    os.utime(target, ns=(before.st_atime_ns, before.st_mtime_ns))
    ensure_graph_state(repo)
    state = cached_graph_state(repo)
    assert state is not None
    assert state[1]["target.py"].definitions[0].name == "ccc"
