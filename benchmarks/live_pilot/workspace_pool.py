"""Isolated blastradius==1.3.0 pilot venv, Onyx base cache, and per-run workspace pool."""

from __future__ import annotations

import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

from .manifest import (
    BLASTRADIUS_DIST_NAME,
    BLASTRADIUS_VERSION,
    MAX_BASE_CACHE_BYTES,
    MAX_WARM_HEAD_CHECK_S,
    ONYX_REPO_URL,
    ONYX_SHA,
)

REPO_SRC_ROOT = Path(__file__).resolve().parents[2] / "src"


def default_pilot_root() -> Path:
    """Return %TEMP%/br_pilot (or OS temp equivalent)."""
    return Path(tempfile.gettempdir()) / "br_pilot"


def default_pilot_venv() -> Path:
    """Return default isolated pilot venv path."""
    return default_pilot_root() / "venv_v140"


def pilot_python_path(venv_dir: Path) -> Path:
    """Return the Python executable inside a venv on Windows or POSIX."""
    win_py = venv_dir / "Scripts" / "python.exe"
    if win_py.exists():
        return win_py
    posix_py = venv_dir / "bin" / "python"
    if posix_py.exists():
        return posix_py
    return win_py if os.name == "nt" else posix_py


def _utf8_env() -> dict[str, str]:
    env = os.environ.copy()
    env["PYTHONUTF8"] = "1"
    return env


def _on_rm_error(_func: Any, path: str, _exc_info: Any) -> None:
    """Clear read-only bits on Windows .git pack/index files before deleting."""
    try:
        os.chmod(path, stat.S_IWRITE)
        os.unlink(path)
    except OSError:
        pass


def safe_rmtree(path: Path) -> None:
    """Remove a directory tree reliably on Windows."""
    if not path.exists():
        return
    shutil.rmtree(path, onerror=_on_rm_error)


def _dir_size_bytes(path: Path) -> int:
    total = 0
    for item in path.rglob("*"):
        if item.is_file():
            total += item.stat().st_size
    return total


def _verify_pilot_wheel(venv_python: Path, venv_dir: Path) -> dict[str, Any]:
    probe_code = (
        "import hashlib, importlib.metadata as md, json, pathlib, blastradius; "
        "dist = md.distribution('blastradius-skill'); "
        "mod_file = pathlib.Path(blastradius.__file__).resolve(); "
        "direct_url = dist.read_text('direct_url.json'); "
        "record = dist.read_text('RECORD') or ''; "
        "rec_sha = hashlib.sha256(record.encode('utf-8')).hexdigest(); "
        "print(json.dumps({"
        "'version': blastradius.__version__, "
        "'module_file': str(mod_file), "
        "'dist_version': dist.version, "
        "'direct_url': direct_url, "
        "'record_sha256': rec_sha"
        "}, sort_keys=True))"
    )
    proc = subprocess.run(
        [str(venv_python), "-c", probe_code],
        capture_output=True,
        text=True,
        encoding="utf-8",
        env=_utf8_env(),
        timeout=30,
        check=False,
    )
    if proc.returncode != 0:
        raise RuntimeError(f"Pilot wheel probe failed: {proc.stderr.strip()}")
    info: dict[str, Any] = json.loads(proc.stdout.strip())
    if info["version"] != BLASTRADIUS_VERSION or info["dist_version"] != BLASTRADIUS_VERSION:
        raise RuntimeError(
            f"Expected blastradius=={BLASTRADIUS_VERSION}, got {info['version']!r}"
        )
    mod_path = Path(info["module_file"]).resolve()
    if mod_path.is_relative_to(REPO_SRC_ROOT.resolve()):
        raise RuntimeError(f"Pilot venv points at local editable source: {mod_path}")
    if not mod_path.is_relative_to(venv_dir.resolve()):
        raise RuntimeError(f"Pilot module outside venv_dir: {mod_path}")
    if info.get("direct_url"):
        parsed_du = json.loads(info["direct_url"])
        if parsed_du.get("dir_info", {}).get("editable"):
            raise RuntimeError("Pilot wheel must not be an editable install")
    info["venv_python"] = str(venv_python)
    return info


def ensure_pilot_venv(
    venv_dir: Path,
    *,
    local_wheel: Path | None = None,
) -> dict[str, Any]:
    """Create isolated pilot venv if missing, install PyPI or local wheel, and verify."""
    import hashlib

    venv_python = pilot_python_path(venv_dir)
    if not venv_python.exists():
        venv_dir.parent.mkdir(parents=True, exist_ok=True)
        subprocess.run(
            [sys.executable, "-m", "venv", str(venv_dir)],
            check=True,
            env=_utf8_env(),
            timeout=120,
        )
        target_pkg = (
            str(local_wheel.resolve())
            if local_wheel is not None
            else f"{BLASTRADIUS_DIST_NAME}=={BLASTRADIUS_VERSION}"
        )
        subprocess.run(
            [str(venv_python), "-m", "pip", "install", "--no-cache-dir", target_pkg],
            check=True,
            env=_utf8_env(),
            timeout=300,
        )
    info = _verify_pilot_wheel(venv_python, venv_dir)
    if local_wheel is not None and local_wheel.is_file():
        info["wheel_sha256"] = hashlib.sha256(local_wheel.read_bytes()).hexdigest()
        info["local_wheel"] = str(local_wheel.resolve())
    return info


def ensure_base_clean(pilot_root: Path, onyx_sha: str = ONYX_SHA) -> Path:
    """Clone Onyx once at pinned SHA into %TEMP%/br_pilot/base_clean."""
    base_clean = pilot_root / "base_clean"
    if not (base_clean / ".git").exists():
        pilot_root.mkdir(parents=True, exist_ok=True)
        subprocess.run(
            [
                "git",
                "-c",
                "core.longpaths=true",
                "clone",
                "--filter=blob:none",
                ONYX_REPO_URL,
                str(base_clean),
            ],
            check=True,
            env=_utf8_env(),
            timeout=600,
        )
        subprocess.run(
            ["git", "-C", str(base_clean), "-c", "core.longpaths=true", "checkout", onyx_sha],
            check=True,
            env=_utf8_env(),
            timeout=300,
        )
    head = subprocess.check_output(
        ["git", "-C", str(base_clean), "rev-parse", "HEAD"],
        text=True,
        encoding="utf-8",
        timeout=30,
    ).strip()
    if head != onyx_sha:
        raise RuntimeError(f"base_clean HEAD {head} != expected {onyx_sha}")
    return base_clean


def ensure_base_warm(
    pilot_root: Path,
    venv_python: Path,
    base_clean: Path,
) -> dict[str, Any]:
    """Build ONE pre-warmed copy at base_warm and verify size <= 50 MiB and check < 5s."""
    base_warm = pilot_root / "base_warm"
    if not (base_warm / ".blastradius" / "cache.sqlite").is_file():
        if base_warm.exists():
            safe_rmtree(base_warm)
        shutil.copytree(base_clean, base_warm, symlinks=False)
        prep = subprocess.run(
            [str(venv_python), "-m", "blastradius", "prepare", "--repo", str(base_warm), "--json"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            env=_utf8_env(),
            timeout=300,
            check=False,
        )
        if prep.returncode != 0:
            raise RuntimeError(f"base_warm prepare failed: {prep.stderr.strip()}")
    cache_bytes = _dir_size_bytes(base_warm / ".blastradius")
    if cache_bytes > MAX_BASE_CACHE_BYTES:
        raise RuntimeError(f".blastradius size {cache_bytes} > {MAX_BASE_CACHE_BYTES}")
    t0 = time.perf_counter()
    chk = subprocess.run(
        [
            str(venv_python),
            "-m",
            "blastradius",
            "check",
            "--repo",
            str(base_warm),
            "--json",
            "--strict",
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        env=_utf8_env(),
        timeout=60,
        check=False,
    )
    warm_check_s = round(time.perf_counter() - t0, 4)
    if chk.returncode != 0:
        raise RuntimeError(f"base_warm clean check failed: {chk.stderr.strip()}")
    if warm_check_s >= MAX_WARM_HEAD_CHECK_S:
        raise RuntimeError(
            f"base_warm clean check took {warm_check_s}s >= {MAX_WARM_HEAD_CHECK_S}s"
        )
    return {
        "base_warm_path": str(base_warm),
        "cache_bytes": cache_bytes,
        "warm_head_check_s": warm_check_s,
    }


def create_run_workspace(pilot_root: Path, run_id: str, arm: str) -> Path:
    """Copy clean or warm base into %TEMP%/br_pilot/runs/<run_id>."""
    run_dir = pilot_root / "runs" / run_id
    if run_dir.exists():
        safe_rmtree(run_dir)
    run_dir.parent.mkdir(parents=True, exist_ok=True)
    source = pilot_root / ("base_clean" if arm == "plain" else "base_warm")
    if not source.exists():
        raise FileNotFoundError(f"Missing base workspace: {source}")
    shutil.copytree(source, run_dir, symlinks=False)
    if arm == "plain" and (run_dir / ".blastradius").exists():
        safe_rmtree(run_dir / ".blastradius")
    return run_dir


def archive_git_artifacts(run_dir: Path, archive_dir: Path) -> dict[str, Any]:
    """Capture git diff and git status --porcelain before deleting the run workspace."""
    archive_dir.mkdir(parents=True, exist_ok=True)
    diff_out = subprocess.check_output(
        ["git", "-C", str(run_dir), "diff"],
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=60,
    )
    status_out = subprocess.check_output(
        ["git", "-C", str(run_dir), "status", "--porcelain"],
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=60,
    )
    (archive_dir / "git_diff.patch").write_text(diff_out, encoding="utf-8")
    (archive_dir / "git_status.txt").write_text(status_out, encoding="utf-8")
    modified_files = [
        line[3:].strip() for line in status_out.splitlines() if len(line) >= 4
    ]
    return {
        "diff_bytes": len(diff_out.encode("utf-8")),
        "modified_files": sorted(modified_files),
    }


def cleanup_all(pilot_root: Path) -> None:
    """Remove all temporary pilot directories including base caches and venv."""
    safe_rmtree(pilot_root)
