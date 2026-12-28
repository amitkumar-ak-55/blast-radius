"""Independent consumer inventory for the required Python-slice gate."""

from __future__ import annotations

import ast
import json
import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import Any

from .gate_adapters import _breaks, _check, _edit, _restore, _result


def _call_name(node: ast.Call) -> str | None:
    if isinstance(node.func, ast.Name):
        return node.func.id
    if isinstance(node.func, ast.Attribute):
        return node.func.attr
    return None


def _inventory(repo: Path) -> list[tuple[str, int]]:
    values: list[tuple[str, int]] = []
    for path in sorted((repo / "backend").rglob("*.py")):
        relative = path.relative_to(repo).as_posix()
        if relative == "backend/onyx/utils/datetime.py":
            continue
        try:
            tree = ast.parse(path.read_text(encoding="utf-8-sig"), filename=str(path))
        except (OSError, SyntaxError, UnicodeError):
            continue
        for node in ast.walk(tree):
            if isinstance(node, ast.Call) and _call_name(node) == "datetime_to_utc":
                item = (relative, node.lineno)
                values.append(item)
    return sorted(set(values))


def pinned_sites() -> list[tuple[str, int]]:
    """Return every external consumer of the pinned datetime producer."""
    fixture = Path(__file__).with_name("fixtures") / "gate9_consumers.json"
    values = [(file, line) for file, line in json.loads(fixture.read_bytes())]
    if len(set(values)) != 55 or len(values) != 55 or len({p for p, _ in values}) != 29:
        raise ValueError("Invalid external consumer inventory")
    return sorted(values)


def exact_sites(measurement: dict[str, Any]) -> bool:
    from .gates import _signature_valid

    result = measurement.get("payload", {}).get("result", {})
    expected = pinned_sites() + [("backend/onyx/utils/datetime.py", 26)]
    return (
        measurement.get("status") == "PASS" and measurement.get("returncode") == 0
        and _signature_valid(result)
        and sorted((item["file"], item["line"]) for item in _breaks(measurement))
        == sorted(expected)
    )


def _verified_inventory(repo: Path) -> list[tuple[str, int]]:
    values = pinned_sites()
    inventory: list[tuple[str, int]] = []
    for relative, line in values:
        path = repo / relative
        if not path.is_file():
            raise FileNotFoundError(f"Gate 9 fixture file is missing: {relative}")
        tree = ast.parse(path.read_text(encoding="utf-8-sig"), filename=str(path))
        calls = {
            node.lineno for node in ast.walk(tree)
            if isinstance(node, ast.Call) and _call_name(node) == "datetime_to_utc"
        }
        if line not in calls:
            raise ValueError(
                "Gate 9 anchor is not a datetime_to_utc call: "
                f"{relative}:{line}"
            )
        inventory.append((relative, int(line)))
    if len(inventory) != len(set(inventory)):
        raise ValueError("Gate 9 inventory has duplicate anchors")
    return sorted(inventory)


def _changed_files(repo: Path) -> list[str]:
    result = subprocess.run(
        ["git", "-C", str(repo), "diff", "--name-only", "HEAD"],
        capture_output=True, text=True, check=False,
    )
    if result.returncode != 0:
        raise RuntimeError("Gate 9 fixture Git diff failed")
    return sorted(result.stdout.splitlines())


def gate_python_slice(repo: Path) -> dict[str, Any]:
    """Verify the complete external consumer inventory independently of Gate 4."""
    import time

    started = time.perf_counter()
    anchor = "def datetime_to_utc(dt: datetime) -> datetime:"
    full_inventory = _inventory(repo)
    inventory = _verified_inventory(repo)
    if full_inventory != inventory:
        raise ValueError("Pinned consumer inventory differs from source discovery")
    expected_files = sorted({item[0] for item in inventory})
    try:
        with tempfile.TemporaryDirectory(prefix="br_gate9_slice_") as temporary:
            slice_repo = Path(temporary) / "slice"
            slice_repo.mkdir(parents=True)
            shutil.copy2(repo / "pyproject.toml", slice_repo / "pyproject.toml")
            for relative, _line in inventory:
                target = slice_repo / relative
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(repo / relative, target)
            producer_target = slice_repo / "backend/onyx/utils/datetime.py"
            producer_target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(repo / "backend/onyx/utils/datetime.py", producer_target)
            _copy_package_markers(repo, slice_repo, inventory)
            _initialize_fixture_git(slice_repo)
            if _changed_files(slice_repo):
                raise ValueError("Gate 9 fixture baseline is dirty")
            slice_path = slice_repo / "backend/onyx/utils/datetime.py"
            try:
                _edit(
                    slice_path,
                    anchor,
                    "def datetime_to_utc(dt: datetime, tz_name: str) -> datetime:",
                )
                changed_files = _changed_files(slice_repo)
                if changed_files != ["backend/onyx/utils/datetime.py"]:
                    raise ValueError(f"Gate 9 fixture mutation scope invalid: {changed_files}")
                measured = _check(slice_repo, persist=False, timeout=300)
            finally:
                _restore(slice_repo)
            if _changed_files(slice_repo):
                raise ValueError("Gate 9 did not restore the clean fixture")
        all_observed = sorted(
            (str(item.get("file")), int(item.get("line", 0)))
            for item in _breaks(measured)
        )
        expected_set = set(inventory)
        observed_set = set(all_observed)
        missing = sorted(expected_set - observed_set)
        unexpected = sorted(observed_set - expected_set)
        producer_local = [
            item for item in unexpected
            if item == ("backend/onyx/utils/datetime.py", 26)
        ]
        external_unexpected = [item for item in unexpected if item not in producer_local]
        status = (
            "PASS"
            if exact_sites(measured) and not missing and not external_unexpected
            else "FAIL"
        )
        return _result(
            "9",
            started,
            status=status,
            expected_sites=len(inventory),
            expected_files=len(expected_files),
            full_repository_sites=len(full_inventory),
            full_repository_files=len({item[0] for item in full_inventory}),
            observed_sites=len(all_observed) - len(producer_local),
            inventory=inventory,
            observed=all_observed,
            missing=missing,
            unexpected=unexpected,
            producer_local=producer_local,
            external_unexpected=external_unexpected,
            measurement=measured,
            changed_files=changed_files,
            independent=True,
        )
    except (OSError, ValueError, SyntaxError, TypeError) as exc:
        return _result("9", started, status="FAIL", error=str(exc), independent=True)


def _copy_package_markers(repo: Path, fixture: Path, inventory: list[tuple[str, int]]) -> None:
    relatives = {relative for relative, _line in inventory}
    relatives.add("backend/onyx/utils/datetime.py")
    for relative in sorted(relatives):
        source = repo / relative
        for parent in source.parents:
            if parent == repo or not parent.is_relative_to(repo):
                break
            marker = parent / "__init__.py"
            if marker.is_file():
                target = fixture / marker.relative_to(repo)
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(marker, target)


def _initialize_fixture_git(fixture: Path) -> None:
    commands = (
        ("init", "-q"),
        ("config", "user.name", "BlastRadius Gate 9"),
        ("config", "user.email", "gate9@localhost"),
        ("add", "--all"),
        ("commit", "-q", "-m", "Gate 9 baseline"),
    )
    for command in commands:
        result = subprocess.run(
            ["git", "-c", f"safe.directory={fixture}", "-C", str(fixture), *command],
            capture_output=True,
            text=True,
            check=False,
        )
        if result.returncode != 0:
            raise RuntimeError(f"Gate 9 fixture Git command failed: git {' '.join(command)}")
