"""Opt-in, low-overhead stage tracing for focused performance diagnostics."""

from __future__ import annotations

import json
import os
import tempfile
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path


class StageTrace:
    """Persist stage durations after every completed stage when explicitly enabled."""

    def __init__(self) -> None:
        raw_path = os.environ.get("BLASTRADIUS_PROFILE_PATH", "")
        self._path = Path(raw_path) if raw_path else None
        self._stages: dict[str, dict[str, float | int]] = {}

    @property
    def enabled(self) -> bool:
        return self._path is not None

    @contextmanager
    def stage(self, name: str) -> Iterator[None]:
        if not self.enabled:
            yield
            return
        started = time.perf_counter()
        try:
            yield
        finally:
            entry = self._stages.setdefault(name, {"seconds": 0.0, "count": 0})
            entry["seconds"] = float(entry["seconds"]) + (time.perf_counter() - started)
            entry["count"] = int(entry["count"]) + 1
            self._persist()

    def add_counts(self, **counts: int) -> None:
        if not self.enabled:
            return
        for key, value in counts.items():
            entry = self._stages.setdefault(key, {"seconds": 0.0, "count": 0})
            entry["count"] = int(entry["count"]) + value
        self._persist()

    def _persist(self) -> None:
        assert self._path is not None
        self._path.parent.mkdir(parents=True, exist_ok=True)
        payload = {"stages": self._stages}
        fd, raw_tmp = tempfile.mkstemp(
            prefix=f".{self._path.name}.", suffix=".tmp", dir=self._path.parent
        )
        tmp = Path(raw_tmp)
        try:
            with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as stream:
                json.dump(payload, stream, sort_keys=True, separators=(",", ":"))
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(tmp, self._path)
        finally:
            tmp.unlink(missing_ok=True)


TRACE = StageTrace()
