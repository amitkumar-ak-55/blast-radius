"""Interactive TTY consent flow and shared onboarding orchestration."""

from __future__ import annotations

import json
import os
import sys
from collections.abc import Iterable
from pathlib import Path
from typing import Any

from blastradius import __version__
from blastradius.setup.adapters import (
    ADAPTERS,
    build_install_plan,
    detect_clients,
    detection_evidence,
    get_adapter,
    normalize_clients,
)
from blastradius.setup.manifest import (
    MANIFEST_REL,
    build_manifest,
    manifest_is_intact,
    manifest_text,
    read_manifest,
    write_manifest,
)
from blastradius.setup.plan import InstallPlan, apply_changes, read_text_if_exists
from blastradius.setup.runtime import ensure_launcher_permissions, verify_launcher


def is_interactive() -> bool:
    """Return whether both stdin and stdout are real terminals."""
    try:
        return bool(sys.stdin.isatty() and sys.stdout.isatty())
    except (AttributeError, ValueError, OSError):
        return False


def resolve_repo_root(raw_repo: str | None, *, cwd: Path | None = None) -> Path:
    """Resolve ``--repo``, the environment override, or the nearest repo marker."""
    base = (cwd or Path.cwd()).expanduser().resolve()
    if raw_repo:
        candidate = Path(raw_repo).expanduser()
        if not candidate.is_absolute():
            candidate = base / candidate
        candidate = candidate.resolve()
        if not candidate.is_dir():
            raise ValueError(f"repository path is not a directory: {candidate}")
        return candidate
    env_repo = os.environ.get("BLASTRADIUS_REPO_ROOT")
    if env_repo:
        candidate = Path(env_repo).expanduser().resolve()
        if not candidate.is_dir():
            raise ValueError(f"BLASTRADIUS_REPO_ROOT is not a directory: {candidate}")
        return candidate
    for current in (base, *base.parents):
        if (current / ".git").exists() or (current / "pyproject.toml").is_file():
            return current
    raise ValueError(
        "could not determine the repository root; cd into a project or pass --repo PATH"
    )


def refuse_home(repo_root: Path, raw_repo: str | None) -> None:
    """Refuse an implicit install directly in the user's home directory."""
    if raw_repo is None and repo_root == Path.home().expanduser().resolve():
        raise ValueError(
            "refusing to install BlastRadius directly in your home directory; "
            "cd into a project or pass --repo PATH"
        )


def prompt_consent(question: str, *, stream: Any = None) -> bool:
    """Ask a single ``[y/N]`` question; EOF, Enter, and Ctrl+C abort cleanly."""
    prompt = f"{question} [y/N] "
    try:
        if stream is None:
            answer = input(prompt)
        else:
            print(prompt, end="", file=stream, flush=True)
            answer = sys.stdin.readline()
    except (EOFError, KeyboardInterrupt):
        print("\nAborted.", file=sys.stderr)
        return False
    if answer.strip().lower() not in ("y", "yes"):
        print("Aborted.", file=sys.stderr)
        return False
    return True


def _manifest_action(plan: InstallPlan) -> str:
    before = read_text_if_exists(plan.repo_root / Path(MANIFEST_REL))
    after = manifest_text(build_manifest(plan, __version__, plan.changes))
    if before is None:
        return "create"
    return "unchanged" if before == after else "update"


def plan_payload(plan: InstallPlan) -> dict[str, Any]:
    """Return the exact machine-readable transaction preview."""
    files = [
        {
            "action": change.action,
            "description": change.description,
            "path": change.path,
        }
        for change in plan.writes
    ]
    manifest_action = _manifest_action(plan)
    if manifest_action != "unchanged":
        files.append(
            {
                "action": manifest_action,
                "description": "install ownership manifest",
                "path": MANIFEST_REL,
            }
        )
    files.sort(key=lambda item: item["path"])
    return {
        "clients": list(plan.clients),
        "files": files,
        "launcher": " ".join((*plan.launcher_command, "serve")),
        "repo_root": str(plan.repo_root),
        "warnings": list(plan.warnings),
    }


def preview_lines(plan: InstallPlan) -> tuple[str, ...]:
    """Render a crisp human transaction preview with detection evidence."""
    evidence = detection_evidence(plan.repo_root)
    lines = [
        f"BlastRadius {__version__} onboarding",
        f"Project: {plan.repo_root}",
        "Detected clients:",
    ]
    for name in plan.clients:
        adapter = get_adapter(name)
        found = evidence.get(name, [])
        detail = "; ".join(found) if found else "selected explicitly"
        lines.append(f"  - {adapter.label} ({name}): {detail}")
    if not any(evidence.values()):
        lines.append("  (no client markers found; using the default selection)")
    lines.extend(
        [
            f"Launcher: {' '.join((*plan.launcher_command, 'serve'))}",
            "Files:",
        ]
    )
    for item in plan_payload(plan)["files"]:
        lines.append(f"  {item['action']:<6} {item['path']}")
    for warning in plan.warnings:
        lines.append(f"Warning: {warning}")
    return tuple(lines)


def _emit(text: str, *, json_output: bool, payload: dict[str, Any] | None = None) -> None:
    if json_output and payload is not None:
        print(json.dumps(payload, indent=2, sort_keys=True))
    else:
        print(text)


def apply_plan(plan: InstallPlan) -> tuple[list[str], bool, list[str]]:
    """Persist ownership manifest first, then apply changes and verify MCP handshake."""
    manifest = build_manifest(plan, __version__, plan.changes)
    manifest_written = write_manifest(plan.repo_root, manifest)
    updated = apply_changes(plan.repo_root, plan.changes)
    if manifest_written:
        updated.append(MANIFEST_REL)
    ensure_launcher_permissions(plan.repo_root)
    handshake = verify_launcher(plan.repo_root)
    warnings = list(plan.warnings)
    if not handshake.ok:
        warnings.append(f"launcher verification failed: {handshake.error}")
    return sorted(updated), handshake.ok, warnings


def run_install(
    repo_root: Path,
    clients: Iterable[str],
    *,
    yes: bool,
    dry_run: bool,
    json_output: bool,
    absolute_path: bool = False,
    detection: list[str] | None = None,
    profile: str = "full",
    output_profile: str = "full",
) -> int:
    """Plan and optionally apply one consent-gated onboarding transaction."""
    detected = detection if detection is not None else detect_clients(repo_root)
    selected = normalize_clients(clients, detected)
    plan = build_install_plan(
        repo_root,
        selected,
        package_version=__version__,
        absolute_path=absolute_path,
        profile=profile,
        output_profile=output_profile,
    )
    payload = plan_payload(plan)
    if dry_run:
        payload["dry_run"] = True
        payload["status"] = "planned"
        _emit("\n".join(preview_lines(plan)), json_output=json_output, payload=payload)
        return 0
    if not yes:
        if not is_interactive():
            print(
                "error: non-interactive init requires --client, --repo, and --yes",
                file=sys.stderr,
            )
            return 2
        stream = sys.stderr if json_output else sys.stdout
        print("\n".join(preview_lines(plan)), file=stream)
        prompt_stream = sys.stderr if json_output else None
        if not prompt_consent("Apply these changes?", stream=prompt_stream):
            return 1
    updated, verified, warnings = apply_plan(plan)
    changed = set(updated)
    status = "applied" if verified else "failed_handshake"
    payload.update(
        {
            "applied": True,
            "dry_run": False,
            "files": [item for item in payload["files"] if item["path"] in changed],
            "launcher_verified": verified,
            "status": status,
            "warnings": warnings,
        }
    )
    if verified:
        human = (
            f"BlastRadius installed in {repo_root} for {', '.join(selected)}.\n"
            f"Launcher: {' '.join((*plan.launcher_command, 'serve'))}\n"
            f"Files changed: {len(updated)}"
        )
    else:
        human = (
            f"BlastRadius wrote configs in {repo_root}, but the MCP launcher handshake "
            f"failed.\nRun `blastradius doctor --repo {repo_root}` or "
            f"`blastradius uninstall --repo {repo_root}` to clean up."
        )
    for warning in warnings:
        print(f"warning: {warning}", file=sys.stderr)
    _emit(human, json_output=json_output, payload=payload)
    return 0 if verified else 1


def installed_status(repo_root: Path) -> dict[str, Any]:
    """Return the repo/clients/launcher summary for an existing install."""
    manifest = read_manifest(repo_root)
    intact, reason = manifest_is_intact(repo_root)
    return {
        "clients": list(manifest.clients) if manifest else [],
        "intact": intact,
        "launcher": manifest.launcher if manifest else "",
        "reason": reason,
        "repo_root": str(repo_root),
    }


def print_installed_status(repo_root: Path) -> int:
    """Print doctor/uninstall hints for an intact install and return success."""
    status = installed_status(repo_root)
    print(f"BlastRadius is already installed in {status['repo_root']}.")
    print(f"Clients: {', '.join(status['clients']) or 'none'}")
    print(f"Launcher: {status['launcher']} serve")
    print(f"Run: blastradius doctor --repo {status['repo_root']}")
    print(f"Run: blastradius uninstall --repo {status['repo_root']}")
    return 0


def run_wizard(
    repo_root: Path,
    clients: Iterable[str] | None,
    *,
    yes: bool = False,
    json_output: bool = False,
    dry_run: bool = False,
    absolute_path: bool = False,
    raw_repo: str | None = None,
    profile: str = "full",
    output_profile: str = "full",
) -> int:
    """Run the bare-command interactive onboarding wizard."""
    refuse_home(repo_root, raw_repo)
    intact, reason = manifest_is_intact(repo_root)
    if intact and not dry_run:
        return print_installed_status(repo_root)
    if reason and reason != "install manifest not found":
        print(f"[blastradius] warning: {reason}; repairing install.", file=sys.stderr)
    detected = detect_clients(repo_root)
    selected = normalize_clients(clients, detected)
    plan = build_install_plan(
        repo_root,
        selected,
        package_version=__version__,
        absolute_path=absolute_path,
        profile=profile,
        output_profile=output_profile,
    )
    if json_output:
        print(json.dumps(plan_payload(plan), indent=2, sort_keys=True))
        return 0
    print("\n".join(preview_lines(plan)))
    if dry_run:
        return 0
    if not yes and not prompt_consent("Apply these changes?"):
        return 1
    updated, verified, warnings = apply_plan(plan)
    for warning in warnings:
        print(f"warning: {warning}", file=sys.stderr)
    if not verified:
        print(
            f"error: MCP launcher handshake failed in {repo_root}; "
            f"run `blastradius doctor --repo {repo_root}` or "
            f"`blastradius uninstall --repo {repo_root}`.",
            file=sys.stderr,
        )
        return 1
    print(
        f"BlastRadius installed in {repo_root} for {', '.join(selected)} "
        f"({len(updated)} files, launcher verified: {verified})."
    )
    return 0


def run_doctor(repo_root: Path) -> dict[str, Any]:
    """Compatibility wrapper for the doctor implementation."""
    from blastradius.setup.doctor import run_doctor as doctor

    return doctor(repo_root)


def run_uninstall(
    repo_root: Path,
    *,
    yes: bool,
    dry_run: bool,
    remove_cache: bool,
    json_output: bool,
) -> int:
    """Compatibility wrapper for manifest-backed uninstall."""
    from blastradius.setup.removal import run_uninstall as uninstall

    return uninstall(
        repo_root,
        yes=yes,
        dry_run=dry_run,
        remove_cache=remove_cache,
        json_output=json_output,
    )


def adapter_names() -> tuple[str, ...]:
    """Return supported client names for help text."""
    return tuple(adapter.name for adapter in ADAPTERS)
