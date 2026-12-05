"""Regression tests for typecheck status, scope, and filtered diagnostics."""

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from blastradius.verify_typecheck import execute_cli_typecheck


@pytest.mark.parametrize("tool", ["tsc", "pyright"])
def test_outside_error_counts_before_filtering(tmp_path: Path, tool: str) -> None:
    if tool == "tsc":
        target, other = "app.ts", "other.ts"
        (tmp_path / "tsconfig.json").write_text("{}", encoding="utf-8")
        stdout = "other.ts(3,1): error TS2322: Wrong type"
        code, exit_code = "TS2322", 2
    else:
        target, other = "app.py", "other.py"
        code, exit_code = "reportAssignmentType", 1
        stdout = json.dumps({"generalDiagnostics": [{
            "file": other,
            "range": {"start": {"line": 2}},
            "rule": code,
            "severity": "error",
            "message": "Wrong type",
        }]})
    (tmp_path / target).touch()

    result = execute_cli_typecheck(
        tmp_path, {target},
        which_fn=lambda name: name if name == tool else None,
        run_fn=lambda *_args, **_kwargs: SimpleNamespace(
            returncode=exit_code, stdout=stdout, stderr="",
        ),
    )

    assert result.status == "errors_found"
    assert result.diagnostics == ()
    assert result.outside_prediction_errors == ({
        "file": other, "line": 3, "code": code, "message": "Wrong type",
        "severity": "error", "tool": tool,
    },)
    assert result.checked_scope[0]["exit_code"] == exit_code


def test_clean_python_with_skipped_typescript(tmp_path: Path) -> None:
    for file in ("app.py", "app.ts", "tsconfig.json"):
        (tmp_path / file).touch()

    result = execute_cli_typecheck(
        tmp_path, {"app.py", "app.ts"},
        which_fn=lambda name: name if name == "pyright" else None,
        run_fn=lambda *_args, **_kwargs: SimpleNamespace(
            returncode=0, stdout='{"generalDiagnostics": []}', stderr="",
        ),
    )

    assert result.status == "skipped"
    assert result.checked_scope == ({
        "tool": "pyright", "paths": ["app.py"], "exit_code": 0, "status": "passed",
    },)
    assert result.skipped_scope == ({
        "language": "typescript", "paths": ["tsconfig.json"], "reason": "tsc unavailable",
    },)
    assert "tsc unavailable" in result.notes[0]


@pytest.mark.parametrize("packages", [2, 4])
def test_distinct_typescript_projects(tmp_path: Path, packages: int) -> None:
    files = set()
    for letter in "abcd"[:packages]:
        package = tmp_path / f"pkg-{letter}"
        package.mkdir()
        (package / "tsconfig.json").write_text("{}", encoding="utf-8")
        (package / "app.ts").touch()
        files.add(f"{package.name}/app.ts")

    expected_projects = ["pkg-a", "pkg-b", "pkg-c"][:packages]
    calls = []

    def run(cmd: list[str], *, cwd: str, **_kwargs: object) -> SimpleNamespace:
        assert cmd[1:3] == ["--project", "tsconfig.json"]
        package = Path(cwd).name
        calls.append(package)
        if package == "pkg-b" and packages == 2:
            return SimpleNamespace(
                returncode=2, stdout="app.ts(1,1): error TS2322: Wrong type", stderr="",
            )
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    result = execute_cli_typecheck(tmp_path, files, which_fn=lambda name: name, run_fn=run)

    assert calls == expected_projects
    assert [check["paths"] for check in result.checked_scope] == [
        [f"{package}/tsconfig.json"] for package in expected_projects
    ]
    if packages == 2:
        assert result.status == "errors_found"
        assert result.diagnostics[0]["file"] == "pkg-b/app.ts"
    else:
        assert result.status == "skipped"
        assert result.skipped_scope[0]["paths"] == ["pkg-d/tsconfig.json"]


@pytest.mark.parametrize(
    ("file", "returncode", "output"),
    [
        ("app.py", 0, "{}"),
        ("app.py", 1, '{"generalDiagnostics": []}'),
        ("app.ts", 0, "unexpected compiler output"),
        ("app.ts", 2, "app.ts(1,1): warning TS1234: A warning"),
    ],
)
def test_unclassified_checker_result_fails(
    tmp_path: Path, file: str, returncode: int, output: str
) -> None:
    (tmp_path / file).touch()
    (tmp_path / "tsconfig.json").write_text("{}", encoding="utf-8")
    result = execute_cli_typecheck(
        tmp_path, {file}, which_fn=lambda name: name,
        run_fn=lambda *_args, **_kwargs: SimpleNamespace(
            returncode=returncode, stdout=output, stderr="",
        ),
    )
    assert result.status == "failed"
    assert result.failures
