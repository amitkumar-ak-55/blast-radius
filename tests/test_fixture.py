"""Exact-match verification tests against tests/fixtures/mini_repo and expected_outputs.json."""

from __future__ import annotations

import json
import shutil
from pathlib import Path

import pytest

from blastradius.server import (
    _graph_cache,
    run_get_blast_radius,
    run_get_symbol_callers,
    run_get_type_definition,
)

FIXTURES_DIR = Path(__file__).resolve().parent / "fixtures"
MINI_REPO_SRC = FIXTURES_DIR / "mini_repo"
EXPECTED_PATH = FIXTURES_DIR / "expected_outputs.json"


@pytest.fixture()
def mini_repo(tmp_path: Path) -> Path:
    """Copy mini_repo into tmp_path so fixtures stay untouched."""
    _graph_cache.clear()
    dest = tmp_path / "mini_repo"
    shutil.copytree(MINI_REPO_SRC, dest)
    return dest


@pytest.fixture(scope="module")
def expected() -> dict:
    """Load expected_outputs.json."""
    return json.loads(EXPECTED_PATH.read_text(encoding="utf-8"))


@pytest.mark.parametrize(
    ("symbol", "expected_key"),
    [
        ("create_user", "callers_of_create_user"),
        ("hash_password", "callers_of_hash_password"),
        ("format_email", "callers_of_format_email"),
        ("validate_token", "callers_of_validate_token"),
        ("handle_login", "callers_of_handle_login"),
        ("handle_register", "callers_of_handle_register"),
        ("User", "callers_of_User"),
        ("save", "callers_of_save"),
        ("require_auth", "callers_of_require_auth"),
    ],
)
def test_exact_callers(
    mini_repo: Path, expected: dict, symbol: str, expected_key: str
) -> None:
    """Verify exact caller lists against expected_outputs.json."""
    result = run_get_symbol_callers(symbol, repo_path=str(mini_repo))
    assert result["truncated"] is False
    assert result["ambiguous"] is False

    actual = [
        {
            "file": c["file"],
            "function": c["enclosing_function"],
            "confidence": c["confidence"],
        }
        for c in result["callers"]
    ]
    assert actual == expected[expected_key]
    for c in result["callers"]:
        assert isinstance(c["snippet"], str)
        assert len(c["snippet"]) > 0


def test_blast_radius_create_user(mini_repo: Path, expected: dict) -> None:
    """Verify blast radius of auth.create_user."""
    result = run_get_blast_radius("auth.py", "5-11", repo_path=str(mini_repo))
    assert result["truncated"] is False
    assert [d["name"] for d in result["source_definitions"]] == ["create_user"]

    actual_affected = sorted(
        [
            {
                "file": a["file"],
                "function": a["function"],
                "confidence": a["confidence"],
            }
            for a in result["affected"]
        ],
        key=lambda x: (x["file"], x["function"] or ""),
    )
    exp_affected = sorted(
        expected["blast_radius_of_create_user"]["affected"],
        key=lambda x: (x["file"], x["function"] or ""),
    )
    assert actual_affected == exp_affected

    actual_tests = sorted(t["file"] for t in result["test_files"])
    assert actual_tests == sorted(expected["blast_radius_of_create_user"]["test_files"])


def test_blast_radius_hash_password(mini_repo: Path, expected: dict) -> None:
    """Verify blast radius of utils.hash_password."""
    result = run_get_blast_radius("utils.py", 6, repo_path=str(mini_repo))
    assert result["truncated"] is False
    assert [d["name"] for d in result["source_definitions"]] == ["hash_password"]

    actual_affected = sorted(
        [
            {
                "file": a["file"],
                "function": a["function"],
                "confidence": a["confidence"],
            }
            for a in result["affected"]
        ],
        key=lambda x: (x["file"], x["function"] or ""),
    )
    exp_affected = sorted(
        expected["blast_radius_of_hash_password"]["affected"],
        key=lambda x: (x["file"], x["function"] or ""),
    )
    assert actual_affected == exp_affected

    actual_tests = sorted(t["file"] for t in result["test_files"])
    assert actual_tests == sorted(expected["blast_radius_of_hash_password"]["test_files"])


@pytest.mark.parametrize(
    ("symbol", "expected_key"),
    [
        ("create_user", "type_definition_of_create_user"),
        ("User", "type_definition_of_User"),
        ("hash_password", "type_definition_of_hash_password"),
    ],
)
def test_type_definitions(
    mini_repo: Path, expected: dict, symbol: str, expected_key: str
) -> None:
    """Verify get_type_definition matches expected_outputs.json."""
    result = run_get_type_definition(symbol, repo_path=str(mini_repo))
    assert result["truncated"] is False
    assert len(result["definitions"]) == 1
    defn = result["definitions"][0]
    exp = expected[expected_key]

    assert defn["name"] == exp["name"]
    assert defn["file"] == exp["file"]
    assert defn["kind"] == exp["kind"]
    assert defn["line"] == exp["line"]
    assert defn["signature"] == exp["signature"]
    assert defn["docstring"] == exp["docstring"]


def test_reexport_and_qualified_lookups(mini_repo: Path) -> None:
    """Verify dotted queries work across __init__.py re-exports and Class.method."""
    res_reexport = run_get_type_definition("models.User", repo_path=str(mini_repo))
    assert len(res_reexport["definitions"]) == 1
    assert res_reexport["definitions"][0]["qualified_name"] == "models.user.User"

    res_method = run_get_symbol_callers("User.save", repo_path=str(mini_repo))
    assert res_method["total_callers"] == 1
    assert res_method["callers"][0]["file"] == "auth.py"
    assert res_method["callers"][0]["enclosing_function"] == "create_user"
