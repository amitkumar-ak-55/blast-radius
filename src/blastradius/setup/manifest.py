"""Manifest-backed ownership records for repository-local installs."""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any

from blastradius.setup.config_files import TOML_TABLE, is_owned_claude_hook
from blastradius.setup.jsonc import parse_jsonc
from blastradius.setup.plan import (
    FileChange,
    InstallPlan,
    atomic_write_text,
    normalize_newlines,
    read_text_if_exists,
)

MANIFEST_VERSION = 1
MANIFEST_REL = ".blastradius/install-manifest.json"
_VALID_OPERATIONS = {"whole_file", "marker_block", "json_key", "toml_table", "claude_hook"}


@dataclass(frozen=True)
class ManifestEntry:
    """One file or owned fragment recorded by an install transaction."""

    path: str
    kind: str
    operation: str
    sha256: str
    original_sha256: str = ""
    owner: str = ""
    anchor: str = ""

    @classmethod
    def from_json(cls, raw: Any) -> ManifestEntry:
        if not isinstance(raw, dict):
            raise ValueError("manifest entry must be an object")
        path = str(raw.get("path", ""))
        pure = PurePosixPath(path)
        if not path or pure.is_absolute() or ".." in pure.parts or "\\" in path:
            raise ValueError(f"unsafe manifest path: {path!r}")
        kind = str(raw.get("kind", ""))
        operation = str(raw.get("operation", ""))
        if kind not in ("created", "updated") or operation not in _VALID_OPERATIONS:
            raise ValueError(f"invalid manifest entry for {path}")
        digest = str(raw.get("sha256", ""))
        if not re.fullmatch(r"[0-9a-f]{64}", digest):
            raise ValueError(f"invalid digest for {path}")
        return cls(
            path=path,
            kind=kind,
            operation=operation,
            sha256=digest,
            original_sha256=str(raw.get("original_sha256", "")),
            owner=str(raw.get("owner", "")),
            anchor=str(raw.get("anchor", "")),
        )

    def to_json(self) -> dict[str, str]:
        """Serialize deterministically."""
        return {
            "anchor": self.anchor,
            "kind": self.kind,
            "operation": self.operation,
            "original_sha256": self.original_sha256,
            "owner": self.owner,
            "path": self.path,
            "sha256": self.sha256,
        }


@dataclass(frozen=True)
class InstallManifest:
    """The complete set of files/fragments owned by BlastRadius in one repository."""

    package_version: str
    clients: tuple[str, ...]
    launcher: str
    entries: tuple[ManifestEntry, ...]
    version: int = MANIFEST_VERSION

    def to_json(self) -> dict[str, Any]:
        return {
            "clients": list(self.clients),
            "entries": [entry.to_json() for entry in self.entries],
            "launcher": self.launcher,
            "package_version": self.package_version,
            "version": self.version,
        }


def sha256_text(text: str) -> str:
    """Return the SHA-256 hex digest of newline-normalized UTF-8 text."""
    normalized = normalize_newlines(text)
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()


def sha256_file(path: Path) -> str | None:
    """Return the newline-normalized SHA-256 digest of a text file."""
    try:
        text = path.read_text(encoding="utf-8-sig")
    except (OSError, UnicodeError):
        return None
    return sha256_text(text)


def safe_path(repo_root: Path, relative: str) -> Path:
    pure = PurePosixPath(relative)
    if not relative or pure.is_absolute() or ".." in pure.parts or "\\" in relative:
        raise ValueError(f"unsafe manifest path: {relative!r}")
    root = repo_root.resolve()
    target = (root / Path(relative)).resolve(strict=False)
    try:
        target.relative_to(root)
    except ValueError as exc:
        raise ValueError(f"manifest path escapes repository: {relative}") from exc
    return target


def manifest_status(repo_root: Path) -> tuple[InstallManifest | None, str]:
    """Load the manifest, returning an explicit error string when it is invalid."""
    path = repo_root / Path(MANIFEST_REL)
    if not path.is_file():
        return None, "install manifest not found"
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            raise ValueError("manifest must be a JSON object")
        if raw.get("version") != MANIFEST_VERSION:
            raise ValueError(f"unsupported manifest version: {raw.get('version')!r}")
        entries_raw = raw.get("entries")
        if not isinstance(entries_raw, list):
            raise ValueError("manifest entries must be a list")
        clients = tuple(str(name) for name in raw.get("clients", []))
        return (
            InstallManifest(
                package_version=str(raw.get("package_version", "")),
                clients=clients,
                launcher=str(raw.get("launcher", "")),
                entries=tuple(ManifestEntry.from_json(item) for item in entries_raw),
            ),
            "",
        )
    except (OSError, UnicodeError, json.JSONDecodeError, ValueError) as exc:
        return None, f"invalid install manifest: {exc}"


def read_manifest(repo_root: Path) -> InstallManifest | None:
    """Load a valid manifest or return None."""
    return manifest_status(repo_root)[0]


def build_manifest(
    plan: InstallPlan,
    package_version: str,
    changes: tuple[FileChange, ...],
) -> InstallManifest:
    """Create a deterministic manifest covering every planned owned file."""
    previous = read_manifest(plan.repo_root)
    previous_entries = {entry.path: entry for entry in previous.entries} if previous else {}
    entries: list[ManifestEntry] = []
    seen: set[str] = set()
    for change in changes:
        if change.after is None:
            continue
        old = previous_entries.get(change.path)
        seen.add(change.path)
        entries.append(
            ManifestEntry(
                path=change.path,
                kind=old.kind if old else ("created" if change.before is None else "updated"),
                operation=change.operation,
                sha256=sha256_text(change.after),
                original_sha256=(
                    old.original_sha256
                    if old
                    else sha256_text(change.before)
                    if change.before is not None
                    else ""
                ),
                owner=change.owner,
                anchor=change.anchor,
            )
        )
    entries.extend(entry for path, entry in previous_entries.items() if path not in seen)
    return InstallManifest(
        package_version=package_version,
        clients=plan.clients,
        launcher=plan.launcher_command[0],
        entries=tuple(sorted(entries, key=lambda entry: entry.path)),
    )


def manifest_text(manifest: InstallManifest) -> str:
    """Return the canonical on-disk representation of a manifest."""
    return json.dumps(manifest.to_json(), indent=2, sort_keys=True) + "\n"


def write_manifest(repo_root: Path, manifest: InstallManifest) -> bool:
    """Atomically persist the install manifest, returning whether it changed."""
    target = safe_path(repo_root, MANIFEST_REL)
    text = manifest_text(manifest)
    before = read_text_if_exists(target)
    if before == text:
        return False
    atomic_write_text(target, text)
    return True


def remove_manifest(repo_root: Path) -> bool:
    """Delete the manifest, returning whether it existed."""
    target = safe_path(repo_root, MANIFEST_REL)
    if not target.is_file():
        return False
    target.unlink()
    return True


def _json_has_path(data: Any, dotted: str) -> bool:
    node = data
    for part in dotted.split("."):
        if not isinstance(node, dict) or part not in node:
            return False
        node = node[part]
    return True


def owned_fragment_present(repo_root: Path, entry: ManifestEntry) -> bool:
    """Return whether the manifest's owned fragment still appears in a file."""
    path = safe_path(repo_root, entry.path)
    if entry.operation == "whole_file":
        return path.is_file() and sha256_file(path) == entry.sha256
    try:
        text = read_text_if_exists(path)
    except (OSError, UnicodeError):
        return False
    if text is None:
        return False
    if entry.operation == "marker_block":
        return entry.anchor in text
    if entry.operation == "toml_table":
        return TOML_TABLE in text
    if entry.operation == "claude_hook":
        try:
            data = parse_jsonc(text, entry.path)
        except ValueError:
            return False
        hooks = data.get("hooks")
        if not isinstance(hooks, dict):
            return False
        for ev_name in ("PreToolUse", "Stop"):
            ev_list = hooks.get(ev_name)
            if not isinstance(ev_list, list) or not any(
                isinstance(item, dict)
                and isinstance(item.get("hooks"), list)
                and any(is_owned_claude_hook(h) for h in item["hooks"])
                for item in ev_list
            ):
                return False
        return True
    if entry.operation == "json_key":
        try:
            return _json_has_path(parse_jsonc(text, entry.path), entry.anchor)
        except ValueError:
            return False
    return False


def manifest_is_intact(repo_root: Path) -> tuple[bool, str]:
    """Return whether every manifest-owned file/fragment is present and current."""
    manifest, error = manifest_status(repo_root)
    if manifest is None:
        return False, error
    for entry in manifest.entries:
        path = safe_path(repo_root, entry.path)
        if entry.kind == "created":
            if not path.is_file():
                return False, f"missing owned file: {entry.path}"
            if sha256_file(path) != entry.sha256:
                return False, f"owned file changed: {entry.path}"
        elif not owned_fragment_present(repo_root, entry):
            return False, f"owned fragment missing: {entry.path}"
    return True, ""



