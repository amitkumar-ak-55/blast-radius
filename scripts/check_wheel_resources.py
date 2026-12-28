#!/usr/bin/env python3
"""Build the wheel, install it in an isolated temp venv, and verify skill resources."""

from __future__ import annotations

import os
import hashlib
import json
import importlib.util
import subprocess
import sys
import tempfile
import venv
from pathlib import Path

_EXPECTED_FILES = (
    "SKILL.md",
    "references/limitations.md",
    "references/output-schema.md",
)


def _run(command: list[str], *, cwd: Path | None = None) -> None:
    print("+ " + " ".join(command), file=sys.stderr)
    subprocess.run(command, cwd=str(cwd) if cwd else None, check=True)


def _venv_python(venv_dir: Path) -> Path:
    if os.name == "nt":
        return venv_dir / "Scripts" / "python.exe"
    return venv_dir / "bin" / "python"


def main() -> int:
    """Perform the isolated wheel resource check."""
    repo_root = Path(__file__).resolve().parent.parent
    source_hashes = {
        name: hashlib.sha256((repo_root / name).read_bytes()).hexdigest()
        for name in _EXPECTED_FILES
    }
    with tempfile.TemporaryDirectory(prefix="blastradius-wheel-") as temp:
        work = Path(temp)
        wheel_dir = work / "dist"
        venv_dir = work / "venv"
        wheel_dir.mkdir()
        _run(
            [
                sys.executable,
                "-m",
                "pip",
                "wheel",
                "--no-deps",
                *(["--no-build-isolation"] if importlib.util.find_spec("hatchling") else []),
                "--wheel-dir",
                str(wheel_dir),
                str(repo_root),
            ]
        )
        wheels = sorted(wheel_dir.glob("blastradius_skill-*.whl"))
        if len(wheels) != 1:
            print(f"ERROR: expected one wheel, found {wheels}", file=sys.stderr)
            return 1
        print(
            json.dumps(
                {
                    "wheel": wheels[0].name,
                    "sha256": hashlib.sha256(wheels[0].read_bytes()).hexdigest(),
                },
                sort_keys=True,
            ),
            file=sys.stderr,
        )
        venv.EnvBuilder(with_pip=True, clear=True).create(venv_dir)
        python = _venv_python(venv_dir)
        _run(
            [
                str(python),
                "-m",
                "pip",
                "install",
                "--no-deps",
                "--disable-pip-version-check",
                str(wheels[0]),
            ]
        )
        probe = (
            "import importlib.metadata, sys\n"
            "import hashlib, json\n"
            "from importlib import resources\n"
            "import blastradius\n"
            "from blastradius.setup.resources import missing_resources, skill_files\n"
            f"expected = {list(_EXPECTED_FILES)!r}\n"
            f"source_hashes = {json.dumps(source_hashes, sort_keys=True)}\n"
            "files = skill_files()\n"
            "assert sorted(files) == sorted(expected), sorted(files)\n"
            "assert not missing_resources(), missing_resources()\n"
            "root = resources.files('blastradius.resources')\n"
            "assert root.joinpath('SKILL.md').is_file()\n"
            "for name in expected:\n"
            "    node = root.joinpath(*name.split('/'))\n"
            "    assert node.is_file(), name\n"
            "    assert node.read_text(encoding='utf-8').strip(), name\n"
            "    actual = hashlib.sha256(node.read_bytes()).hexdigest()\n"
            "    assert actual == source_hashes[name], (name, actual, source_hashes[name])\n"
            "installed = importlib.metadata.version('blastradius-skill')\n"
            "assert installed == blastradius.__version__, (installed, blastradius.__version__)\n"
            "print(json.dumps({'version': installed, 'resource_hashes': source_hashes},\n"
            "      sort_keys=True), file=sys.stderr)\n"
        )
        _run([str(python), "-c", probe], cwd=work)
    print("Wheel resource check passed.", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
