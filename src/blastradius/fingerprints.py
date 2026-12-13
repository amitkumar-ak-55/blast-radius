"""Deterministic fingerprints for indexed file and configuration hashes."""

from __future__ import annotations

import hashlib
from collections.abc import Iterable


def digest_pairs(pairs: Iterable[tuple[str, str]]) -> str:
    """Return SHA-256 over sorted POSIX-path and hash pairs."""
    h = hashlib.sha256()
    for key, value in sorted(pairs):
        h.update(key.encode("utf-8"))
        h.update(b"\x00")
        h.update(value.encode("utf-8"))
        h.update(b"\n")
    return h.hexdigest()
