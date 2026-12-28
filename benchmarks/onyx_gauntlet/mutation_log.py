"""Recover recorded edits only when the external attempt holds the owner token."""
import base64
import hashlib
import json
import os
from pathlib import Path
from typing import Any

from .checkpoints import write_json_atomic
from .workspace import _OWNED_TOKENS, _read_owner


def _digest(data: bytes | None) -> str | None:
    return hashlib.sha256(data).hexdigest() if data is not None else None


def _file(root: Path) -> Path:
    owner = _read_owner(root)
    return root.with_name(f".{root.name}.{owner['attempt_id']}.journal.json")


def bind(repo: Path, directory: Path, candidate: str, resume: bool) -> None:
    """Associate an attempt with its external private recovery file."""
    root = repo.resolve()
    key = directory / "workspace-key.json"
    if resume:
        record = json.loads(key.read_bytes())
        if record["candidate"] != candidate or record["root"] != str(root):
            raise PermissionError("Recovery identity mismatch")
        _OWNED_TOKENS[root] = record["token"]
        try:
            _read_owner(root)
            restore(root)
        except BaseException:
            _OWNED_TOKENS.pop(root, None)
            raise
    elif root in _OWNED_TOKENS:
        write_json_atomic(key, {
            "candidate": candidate, "root": str(root), "token": _OWNED_TOKENS[root],
        })


def record_edit(root: Path, path: Path, before: bytes | None, changed: bytes) -> None:
    if root not in _OWNED_TOKENS:
        return
    journal = _file(root)
    items: dict[str, Any] = json.loads(journal.read_bytes()) if journal.exists() else {}
    rel = path.relative_to(root).as_posix()
    if rel not in items:
        meta = path.stat() if before is not None else None
        items[rel] = {
            "before": base64.b64encode(before).decode() if before is not None else None,
            "sha256": _digest(before), "mtime_ns": meta.st_mtime_ns if meta else None,
            "atime_ns": meta.st_atime_ns if meta else None, "edits": [],
        }
    items[rel]["edits"].append(_digest(changed))
    write_json_atomic(journal, items)


def restore(root: Path) -> bool:
    if root not in _OWNED_TOKENS:
        return False
    journal = _file(root)
    if not journal.exists():
        return False
    for rel, data in json.loads(journal.read_bytes()).items():
        path = root / rel
        if path.resolve() != path or not path.is_relative_to(root) or ".." in Path(rel).parts:
            raise PermissionError(f"Unsafe recovery target: {rel}")
        raw = data["before"]
        original = base64.b64decode(raw, validate=True) if raw is not None else None
        current = path.read_bytes() if path.exists() else None
        if _digest(original) != data["sha256"]:
            raise ValueError(f"Damaged backup: {rel}")
        if current != original and _digest(current) not in data["edits"]:
            raise PermissionError(f"Unexpected external change: {rel}")
        if original is None:
            path.unlink(missing_ok=True)
        else:
            path.write_bytes(original)
            if path.read_bytes() != original:
                raise OSError(f"Restore failed: {rel}")
            os.utime(path, ns=(data["atime_ns"], data["mtime_ns"]))
    journal.unlink()
    return True
