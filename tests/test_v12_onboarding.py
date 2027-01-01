"""Tests for v1.2.0 consent onboarding, private launcher, and manifest uninstall."""

from __future__ import annotations

import io
import json
import os
import subprocess
import sys
from pathlib import Path
from unittest.mock import patch

import pytest

from blastradius import __version__, cli
from blastradius.setup import resources
from blastradius.setup.adapters import normalize_clients
from blastradius.setup.config_files import (
    remove_marker,
    set_json_key,
    toml_remove_table,
    toml_table,
    upsert_marker,
)
from blastradius.setup.manifest import MANIFEST_REL, manifest_status
from blastradius.setup.runtime import launcher_command, read_runtime
from blastradius.setup.wizard import prompt_consent, refuse_home, resolve_repo_root

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    """Create a minimal project directory that resolves as a repository root."""
    (tmp_path / "pyproject.toml").write_text('[project]\nname = "onboard"\n', encoding="utf-8")
    return tmp_path


def _snapshot(repo: Path) -> list[str]:
    return sorted(path.relative_to(repo).as_posix() for path in repo.rglob("*"))


def _init(repo: Path, clients: str = "claude", *extra: str) -> int:
    return cli.main(
        ["init", "--client", clients, "--repo", str(repo), "--yes", "--json", *extra]
    )


def _paths(payload: dict[str, object]) -> set[str]:
    return {str(item["path"]) for item in payload["files"]}  # type: ignore[index]


def test_packaged_skill_resources_and_exact_marker_rule() -> None:
    """The wheel carries canonical resources and every instruction uses the exact rule."""
    files = resources.skill_files()
    assert sorted(files) == [
        "SKILL.md",
        "references/limitations.md",
        "references/output-schema.md",
    ]
    assert all(text.strip() for text in files.values())
    rule = resources.ROUTING_RULE
    assert rule == (
        "<!-- blastradius:start --> Before rg or editing any function, class, method, prop, "
        "schema, or HTTP route, call get_blast_radius(symbol=..., view=\"plan\") first. When "
        "view=\"plan\" returns direct_callers_complete: true, trust the listed direct caller "
        "files and jump straight to inspecting/editing them—do NOT run repo-wide rg to "
        "rediscover direct callers (only use targeted search for non-code strings, configs, or "
        "docs if needed). Skip verify_edit_impact when BlastRadius's Stop hook is active. Use "
        "native search/editing for purely local single-function or styling edits. "
        "<!-- blastradius:end -->"
    )
    assert rule.startswith(resources.MARKER_START)
    assert rule.endswith(resources.MARKER_END)
    assert "\n" not in rule
    assert rule in files["SKILL.md"]
    assert resources.missing_resources() == []

    # Root mirrors stay byte-identical for GitHub/docs consumers.
    assert (ROOT / "SKILL.md").read_text(encoding="utf-8") == files["SKILL.md"]
    assert (ROOT / "references" / "limitations.md").read_text(
        encoding="utf-8"
    ) == files["references/limitations.md"]
    assert (ROOT / "references" / "output-schema.md").read_text(
        encoding="utf-8"
    ) == files["references/output-schema.md"]


def test_repo_root_resolution_and_home_guard(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Explicit, environment, and nearest-marker resolution are deterministic."""
    root = repo = tmp_path / "project"
    (repo / "pkg" / "deep").mkdir(parents=True)
    (repo / "pyproject.toml").write_text('[project]\nname = "nested"\n', encoding="utf-8")
    nested = repo / "pkg" / "deep"

    assert resolve_repo_root(str(repo), cwd=nested) == repo.resolve()
    assert resolve_repo_root(None, cwd=nested) == repo.resolve()
    with pytest.raises(ValueError, match="could not determine the repository root"):
        resolve_repo_root(None, cwd=tmp_path)
    monkeypatch.setenv("BLASTRADIUS_REPO_ROOT", str(tmp_path / "missing"))
    with pytest.raises(ValueError, match="BLASTRADIUS_REPO_ROOT is not a directory"):
        resolve_repo_root(None, cwd=nested)
    monkeypatch.setenv("BLASTRADIUS_REPO_ROOT", str(root))
    assert resolve_repo_root(None, cwd=tmp_path) == root.resolve()
    with pytest.raises(ValueError):
        resolve_repo_root(str(tmp_path / "missing"), cwd=nested)

    monkeypatch.setattr("blastradius.setup.wizard.Path.home", lambda: root.resolve())
    with pytest.raises(ValueError):
        refuse_home(root.resolve(), None)
    refuse_home(root.resolve(), str(root))


def test_prompt_consent_defaults_to_no(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Enter, EOF, and Ctrl+C abort; only an explicit yes proceeds."""
    monkeypatch.setattr("builtins.input", lambda _prompt: "")
    assert prompt_consent("Apply?") is False
    assert "Aborted." in capsys.readouterr().err

    monkeypatch.setattr("builtins.input", lambda _prompt: "yes")
    assert prompt_consent("Apply?") is True
    assert capsys.readouterr().err == ""

    def _eof(_prompt: str) -> str:
        raise EOFError

    monkeypatch.setattr("builtins.input", _eof)
    assert prompt_consent("Apply?") is False
    assert "Aborted." in capsys.readouterr().err

    def _interrupt(_prompt: str) -> str:
        raise KeyboardInterrupt

    monkeypatch.setattr("builtins.input", _interrupt)
    assert prompt_consent("Apply?") is False
    assert "Aborted." in capsys.readouterr().err

    stream = io.StringIO()
    monkeypatch.setattr("sys.stdin", io.StringIO("yes\n"))
    assert prompt_consent("Apply?", stream=stream) is True
    assert stream.getvalue() == "Apply? [y/N] "
    assert capsys.readouterr().err == ""


def test_bare_non_tty_invocation_runs_silent_serve(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A bare command with any redirected stream is MCP stdio, never the wizard."""
    monkeypatch.setattr("blastradius.cli._is_tty", lambda _stream: False)
    with patch("blastradius.server.main") as mocked:
        assert cli.main([]) == 0
        mocked.assert_called_once_with()
    assert capsys.readouterr().out == ""

    with patch("blastradius.server.main") as mocked:
        assert cli.main(["serve"]) == 0
        mocked.assert_called_once_with()
    assert capsys.readouterr().out == ""


def test_piped_bare_invocation_emits_only_jsonrpc(repo: Path) -> None:
    """Bare invocation with piped stdin starts MCP and writes no banners to stdout."""
    request = json.dumps(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "protocolVersion": "2024-11-05",
                "capabilities": {},
                "clientInfo": {"name": "pytest", "version": "1.0"},
            },
        }
    )
    env = dict(os.environ)
    env["PYTHONPATH"] = str(SRC)
    proc = subprocess.run(
        [
            sys.executable,
            "-c",
            "from blastradius.cli import main; raise SystemExit(main([]))",
        ],
        input=request + "\n",
        cwd=str(repo),
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert proc.returncode == 0
    lines = [line for line in proc.stdout.splitlines() if line.strip()]
    assert lines
    assert all(json.loads(line)["jsonrpc"] == "2.0" for line in lines)


def test_noninteractive_init_consent_gate(repo: Path) -> None:
    """Non-interactive init refuses to write without --client, --repo, and --yes."""
    before = _snapshot(repo)
    assert cli.main(["init", "--client", "claude", "--repo", str(repo), "--json"]) == 2
    assert _snapshot(repo) == before
    assert cli.main(["init", "--repo", str(repo), "--yes", "--json"]) == 2
    assert _snapshot(repo) == before
    assert cli.main(["init", "--client", "claude", "--yes", "--json"]) == 2
    assert _snapshot(repo) == before
    assert not (repo / ".blastradius").exists()


def test_interactive_init_decline_and_json_stdout_isolation(
    repo: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """The default answer writes nothing, and prompts never corrupt JSON stdout."""
    from blastradius.setup.wizard import prompt_consent as real_prompt

    monkeypatch.setattr("blastradius.setup.wizard.is_interactive", lambda: True)
    monkeypatch.setattr("blastradius.setup.wizard.prompt_consent", lambda *args, **kwargs: False)
    assert cli.main(["init", "--client", "claude", "--repo", str(repo)]) == 1
    declined = capsys.readouterr()
    assert "Files:" in declined.out
    assert not (repo / ".blastradius").exists()

    monkeypatch.setattr("blastradius.setup.wizard.prompt_consent", real_prompt)
    monkeypatch.setattr("sys.stdin", io.StringIO("y\n"))
    assert (
        cli.main(["init", "--client", "claude", "--repo", str(repo), "--json"]) == 0
    )
    applied = capsys.readouterr()
    payload = json.loads(applied.out)
    assert payload["status"] == "applied"
    assert "Apply these changes?" in applied.err
    assert "Apply these changes?" not in applied.out


def test_init_dry_run_prints_exact_plan_and_writes_nothing(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Dry-run previews every planned file and manifest entry with zero writes."""
    before = _snapshot(repo)
    assert (
        cli.main(
            ["init", "--dry-run", "--client", "all", "--repo", str(repo), "--json"]
        )
        == 0
    )
    payload = json.loads(capsys.readouterr().out)
    assert payload["clients"] == ["claude", "cursor", "codex", "gemini"]
    assert payload["dry_run"] is True
    assert payload["status"] == "planned"
    assert payload["launcher"].endswith(" serve")
    paths = _paths(payload)
    assert {
        ".mcp.json",
        ".cursor/mcp.json",
        ".codex/config.toml",
        ".gemini/settings.json",
        "CLAUDE.md",
        "AGENTS.md",
        "GEMINI.md",
        ".claude/settings.json",
        ".claude/skills/blastradius/SKILL.md",
        ".blastradius/.gitignore",
        ".blastradius/install-manifest.json",
    } <= paths
    assert _snapshot(repo) == before
    assert not (repo / ".blastradius").exists()

    assert (
        cli.main(
            [
                "init",
                "--dry-run",
                "--client",
                "claude",
                "--repo",
                str(repo),
                "--yes",
                "--json",
            ]
        )
        == 0
    )
    _ = capsys.readouterr()
    assert _snapshot(repo) == before


def test_init_preserves_user_config_and_is_idempotent(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Init installs packaged skills, preserves unrelated config, and repeats cleanly."""
    (repo / ".mcp.json").write_text(
        json.dumps({"mcpServers": {"other": {"command": "echo"}}}, indent=2) + "\n",
        encoding="utf-8",
    )
    (repo / "CLAUDE.md").write_text("# Team Rules\n\nKeep diffs small.\n", encoding="utf-8")
    (repo / ".codex").mkdir()
    (repo / ".codex" / "config.toml").write_text(
        '[other]\nkey = "value"\n', encoding="utf-8"
    )

    assert _init(repo, "all") == 0
    first = json.loads(capsys.readouterr().out)
    assert ".mcp.json" in _paths(first)

    mcp = json.loads((repo / ".mcp.json").read_text(encoding="utf-8"))
    assert mcp["mcpServers"]["other"] == {"command": "echo"}
    launcher = launcher_command(repo)[0]
    assert mcp["mcpServers"]["blastradius"] == {
        "args": ["serve"],
        "command": launcher,
    }

    claude = (repo / "CLAUDE.md").read_text(encoding="utf-8")
    assert "# Team Rules" in claude
    assert claude.count(resources.ROUTING_RULE) == 1
    assert (repo / ".cursor" / "rules" / "blastradius.mdc").read_text(
        encoding="utf-8"
    ).count(resources.ROUTING_RULE) == 1
    codex = (repo / ".codex" / "config.toml").read_text(encoding="utf-8")
    assert '[other]\nkey = "value"' in codex
    assert codex.count("[mcp_servers.blastradius]") == 1

    assert (repo / ".blastradius" / ".gitignore").read_text(encoding="utf-8") == "*\n"
    installed_skill = repo / ".claude" / "skills" / "blastradius" / "SKILL.md"
    assert installed_skill.read_text(encoding="utf-8") == resources.load_skill_text()

    manifest, error = manifest_status(repo)
    assert manifest is not None and error == ""
    paths = {entry.path for entry in manifest.entries}
    assert ".mcp.json" in paths
    assert ".claude/skills/blastradius/SKILL.md" in paths
    assert ".blastradius/runtime/launcher.py" in paths
    runtime = read_runtime(repo)
    assert runtime is not None
    assert runtime["args"] == ["serve"]
    assert runtime["package_version"] == __version__
    assert Path(runtime["command"]).is_file()

    assert _init(repo, "all") == 0
    second = json.loads(capsys.readouterr().out)
    assert second["files"] == []

    assert (
        cli.main(
            ["init", "--dry-run", "--client", "all", "--repo", str(repo), "--json"]
        )
        == 0
    )
    dry = json.loads(capsys.readouterr().out)
    assert dry["files"] == []


def test_legacy_marker_migration_and_removal(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Older uppercase multi-line blocks are replaced, then removed without user loss."""
    legacy = (
        "# Team Rules\n\n"
        "<!-- BLASTRADIUS:START -->\n"
        "## BlastRadius Dependency Safety\n\n"
        "old instructions\n"
        "<!-- BLASTRADIUS:END -->\n\n"
        "Tail copy.\n"
    )
    (repo / "CLAUDE.md").write_text(legacy, encoding="utf-8")

    assert _init(repo, "claude") == 0
    _ = capsys.readouterr()
    migrated = (repo / "CLAUDE.md").read_text(encoding="utf-8")
    assert "old instructions" not in migrated
    assert migrated.count(resources.ROUTING_RULE) == 1
    assert "# Team Rules" in migrated and "Tail copy." in migrated

    assert cli.main(["uninstall", "--repo", str(repo), "--yes", "--json"]) == 0
    _ = capsys.readouterr()
    restored = (repo / "CLAUDE.md").read_text(encoding="utf-8")
    assert resources.ROUTING_RULE not in restored
    assert "# Team Rules" in restored and "Tail copy." in restored


def test_uninstall_preview_consent_and_owned_removal(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Uninstall previews, requires consent, and keeps files the user modified."""
    assert _init(repo, "all") == 0
    _ = capsys.readouterr()

    rule_path = repo / ".cursor" / "rules" / "blastradius.mdc"
    rule_path.write_text(
        rule_path.read_text(encoding="utf-8") + "\nUser note.\n", encoding="utf-8"
    )
    modified_skill = repo / ".claude" / "skills" / "blastradius" / "SKILL.md"
    modified_skill.write_text("user modified skill\n", encoding="utf-8")

    assert cli.main(["uninstall", "--repo", str(repo), "--dry-run", "--json"]) == 0
    preview = json.loads(capsys.readouterr().out)
    assert preview["status"] == "planned"
    actions = {row["path"]: row["action"] for row in preview["files"]}  # type: ignore[index]
    assert actions[".claude/skills/blastradius/SKILL.md"] == "keep (modified)"
    assert actions[".cursor/rules/blastradius.mdc"] == "remove owned entry (keep file)"
    assert (repo / ".mcp.json").is_file()

    assert cli.main(["uninstall", "--repo", str(repo), "--json"]) == 2
    assert (repo / ".mcp.json").is_file()

    assert cli.main(["uninstall", "--repo", str(repo), "--yes", "--json"]) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["status"] == "removed"
    assert ".mcp.json" in result["removed"]
    assert ".claude/skills/blastradius/SKILL.md" in result["kept"]
    assert not (repo / ".mcp.json").exists()
    assert not (repo / MANIFEST_REL).exists()
    assert modified_skill.read_text(encoding="utf-8") == "user modified skill\n"
    assert resources.ROUTING_RULE not in rule_path.read_text(encoding="utf-8")
    assert "User note." in rule_path.read_text(encoding="utf-8")


def test_uninstall_interactive_preview_and_decline(
    repo: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Interactive uninstall shows the owned plan before asking, and No keeps files."""
    assert _init(repo, "claude") == 0
    _ = capsys.readouterr()
    monkeypatch.setattr("blastradius.setup.removal.is_interactive", lambda: True)
    monkeypatch.setattr(
        "blastradius.setup.removal.prompt_consent", lambda *args, **kwargs: False
    )

    assert cli.main(["uninstall", "--repo", str(repo), "--json"]) == 1
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "BlastRadius uninstall" in captured.err
    assert ".mcp.json" in captured.err
    assert (repo / ".mcp.json").is_file()

    assert cli.main(["uninstall", "--repo", str(repo)]) == 1
    human = capsys.readouterr()
    assert "BlastRadius uninstall" in human.out
    assert ".mcp.json" in human.out
    assert (repo / ".mcp.json").is_file()


def test_uninstall_missing_fragments_preserve_user_files(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Files where the user already removed the owned fragment are left untouched."""
    assert _init(repo, "claude") == 0
    _ = capsys.readouterr()
    claude_path = repo / "CLAUDE.md"
    claude_path.write_text(
        claude_path.read_text(encoding="utf-8").replace(
            resources.ROUTING_RULE, "<!-- removed by the user -->"
        ),
        encoding="utf-8",
    )
    settings_path = repo / ".claude" / "settings.json"
    settings = json.loads(settings_path.read_text(encoding="utf-8"))
    settings["hooks"]["Stop"] = []
    settings_path.write_text(json.dumps(settings, indent=4) + "\n", encoding="utf-8")
    before_claude = claude_path.read_text(encoding="utf-8")
    before_settings = settings_path.read_text(encoding="utf-8")

    assert cli.main(["uninstall", "--repo", str(repo), "--yes", "--json"]) == 0
    result = json.loads(capsys.readouterr().out)
    assert "CLAUDE.md" in result["kept"]
    assert ".claude/settings.json" in result["kept"]
    assert claude_path.read_text(encoding="utf-8") == before_claude
    assert settings_path.read_text(encoding="utf-8") == before_settings


def test_uninstall_remove_cache_and_unsafe_manifest(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """--remove-cache deletes known cache files; unsafe manifest paths are rejected."""
    assert _init(repo, "claude") == 0
    _ = capsys.readouterr()
    cache = repo / ".blastradius"
    (cache / "cache.json").write_text("{}", encoding="utf-8")
    (cache / "active_session.json").write_text("{}", encoding="utf-8")
    (cache / "sessions").mkdir()
    (cache / "sessions" / "session_1.json").write_text("{}", encoding="utf-8")

    assert (
        cli.main(
            ["uninstall", "--repo", str(repo), "--yes", "--remove-cache", "--json"]
        )
        == 0
    )
    result = json.loads(capsys.readouterr().out)
    assert ".blastradius/cache.json" in result["removed"]
    assert ".blastradius/sessions" in result["removed"]
    assert not cache.exists()

    unsafe = repo / ".blastradius"
    unsafe.mkdir()
    manifest = {
        "clients": ["claude"],
        "entries": [
            {
                "anchor": "",
                "kind": "created",
                "operation": "whole_file",
                "original_sha256": "",
                "owner": "claude",
                "path": "../escape.txt",
                "sha256": "0" * 64,
            }
        ],
        "launcher": "",
        "package_version": __version__,
        "version": 1,
    }
    (unsafe / "install-manifest.json").write_text(
        json.dumps(manifest), encoding="utf-8"
    )
    assert cli.main(["uninstall", "--repo", str(repo), "--yes", "--json"]) == 1
    assert not (repo.parent / "escape.txt").exists()


def test_doctor_reports_health_and_detects_config_drift(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Doctor validates install ownership, effective config, launcher, and 5 tools."""
    assert cli.main(["doctor", "--repo", str(repo), "--json"]) == 1
    before = json.loads(capsys.readouterr().out)
    assert before["healthy"] is False
    assert before["installed"] is False
    assert before["checks"]["resources"] is True

    assert _init(repo, "claude") == 0
    _ = capsys.readouterr()
    assert cli.main(["doctor", "--repo", str(repo), "--json"]) == 0
    healthy = json.loads(capsys.readouterr().out)
    assert healthy["healthy"] is True
    assert healthy["installed"] is True
    assert all(healthy["checks"].values())
    assert healthy["launcher"]["handshake"]["ok"] is True
    assert healthy["launcher"]["handshake"]["tools"] == [
        "get_architecture_view",
        "get_blast_radius",
        "get_symbol_context",
        "trace_error",
        "verify_edit_impact",
    ]
    assert healthy["manifest"]["intact"] is True
    assert all(healthy["resources"].values())

    mcp_path = repo / ".mcp.json"
    data = json.loads(mcp_path.read_text(encoding="utf-8"))
    data["mcpServers"]["blastradius"]["args"] = ["not-serve"]
    mcp_path.write_text(json.dumps(data), encoding="utf-8")
    assert cli.main(["doctor", "--repo", str(repo), "--json"]) == 1
    drifted = json.loads(capsys.readouterr().out)
    assert drifted["healthy"] is False
    assert drifted["checks"]["configs"] is False


def test_doctor_ignores_tampered_manifest_launcher(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Doctor runs only the canonical repo launcher, never a manifest-supplied path."""
    assert _init(repo, "claude") == 0
    _ = capsys.readouterr()
    manifest_path = repo / MANIFEST_REL
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["launcher"] = str(repo / "not-the-launcher.exe")
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")

    assert cli.main(["doctor", "--repo", str(repo), "--json"]) == 1
    report = json.loads(capsys.readouterr().out)
    assert report["healthy"] is False
    assert report["checks"]["launcher_recorded"] is False
    assert report["launcher"]["matches_manifest"] is False
    assert "not-the-launcher.exe" not in report["launcher"]["command"]
    assert report["launcher"]["handshake"]["ok"] is True


def test_surgical_config_helpers_and_client_normalization() -> None:
    """JSON/TOML/marker edits preserve unrelated content and are idempotent."""
    raw = json.dumps({"mcpServers": {"other": {"command": "echo"}}})
    updated = set_json_key(
        raw,
        ".mcp.json",
        "mcpServers.blastradius",
        {"args": ["serve"], "command": "/repo/.blastradius/bin/blastradius"},
    )
    data = json.loads(updated)
    assert data["mcpServers"]["other"] == {"command": "echo"}
    assert data["mcpServers"]["blastradius"]["args"] == ["serve"]

    original_toml = '[other]\nkey = "value"\n'
    added = toml_table(original_toml, ("/repo/.blastradius/bin/blastradius",))
    assert '[other]\nkey = "value"' in added
    assert added.count("[mcp_servers.blastradius]") == 1
    assert toml_table(added, ("/repo/.blastradius/bin/blastradius",)) == added
    removed = toml_remove_table(added)
    assert '[other]\nkey = "value"' in removed
    assert "[mcp_servers.blastradius]" not in removed

    marker = upsert_marker("# Guide\n\nKeep this.\n")
    assert marker.count(resources.ROUTING_RULE) == 1
    assert upsert_marker(marker) == marker
    assert remove_marker(marker) == "# Guide\n\nKeep this.\n"
    legacy = (
        "# Guide\n\n<!-- BLASTRADIUS:START -->\nold block\n<!-- BLASTRADIUS:END -->\n"
    )
    migrated = upsert_marker(legacy)
    assert "old block" not in migrated
    assert migrated.count(resources.ROUTING_RULE) == 1

    assert normalize_clients(["cursor,claude"], []) == ("claude", "cursor")
    assert normalize_clients(None, []) == ("claude",)
    assert normalize_clients(["all"], []) == ("claude", "cursor", "codex", "gemini")
    with pytest.raises(ValueError):
        normalize_clients(["claude", "unknown"], [])


def test_toml_fallback_is_scoped_to_blastradius_table() -> None:
    """The Python 3.10 fallback parses only the owned TOML table."""
    from blastradius.setup.config_files import _toml_entry_fallback

    raw = (
        '[other]\ncommand = "wrong"\nargs = ["nope"]\n\n'
        '[mcp_servers.blastradius]\ncommand = "right"\nargs = ["serve"]\n'
    )
    entry = _toml_entry_fallback(raw)
    assert entry == {"args": ["serve"], "command": "right"}
    assert _toml_entry_fallback('[other]\ncommand = "wrong"\n') is None

    windows = (
        "[mcp_servers.blastradius]\n"
        'command = "C:\\\\Users\\\\me\\\\blastradius.cmd"\n'
        'args = ["serve"]\n'
    )
    assert _toml_entry_fallback(windows) == {
        "args": ["serve"],
        "command": "C:\\Users\\me\\blastradius.cmd",
    }


def test_remove_marker_preserves_unrelated_whitespace() -> None:
    """Removal touches only the owned block and its separating blank lines."""
    original = f"\n# Guide  \n\n{resources.ROUTING_RULE}\n\nTail  \n\n"
    assert remove_marker(original) == "\n# Guide  \n\nTail  \n"
    assert remove_marker(resources.ROUTING_RULE) == ""
    assert remove_marker("# Guide\n") == "# Guide\n"


@pytest.mark.skipif(os.name == "nt", reason="POSIX mode bits are not meaningful on Windows")
def test_atomic_write_preserves_existing_mode(tmp_path: Path) -> None:
    """Replacing an existing config must not reset its file permissions."""
    from blastradius.setup.plan import atomic_write_text

    target = tmp_path / "config.json"
    target.write_text("old\n", encoding="utf-8")
    target.chmod(0o640)
    atomic_write_text(target, "new\n")
    assert target.read_text(encoding="utf-8") == "new\n"
    assert target.stat().st_mode & 0o777 == 0o640
