"""Structured audit-event sinks for A4P authorization lifecycle events."""

from __future__ import annotations

import json
import os
import threading
from collections.abc import Mapping
from pathlib import Path
from typing import Any, Protocol

from a4p.errors import IntentAuditError


class A4PAuditSink(Protocol):
    """Receives structured audit events as JSON-serializable mappings."""

    def record(self, event: Mapping[str, Any]) -> None:
        """Persist or forward one audit event."""


class InMemoryIntentAuditSink:
    """In-memory audit sink useful for tests and local wiring."""

    def __init__(self) -> None:
        self._events: list[dict[str, Any]] = []
        self._lock = threading.Lock()

    def record(self, event: Mapping[str, Any]) -> None:
        with self._lock:
            self._events.append(dict(event))

    @property
    def events(self) -> list[dict[str, Any]]:
        with self._lock:
            return [dict(item) for item in self._events]

    def clear(self) -> None:
        with self._lock:
            self._events.clear()


class JsonlIntentAuditSink:
    """Append audit events as JSON Lines with best-effort cross-thread locking."""

    def __init__(self, path: str | os.PathLike[str]) -> None:
        self.path = Path(path)
        self._lock = threading.Lock()

    def record(self, event: Mapping[str, Any]) -> None:
        try:
            line = json.dumps(dict(event), ensure_ascii=False, sort_keys=True) + "\n"
        except (TypeError, ValueError):
            raise IntentAuditError() from None
        try:
            with self._lock:
                self.path.parent.mkdir(parents=True, exist_ok=True)
                with open(self.path, "a", encoding="utf-8") as handle:
                    handle.write(line)
                    handle.flush()
        except OSError:
            raise IntentAuditError() from None


__all__ = [
    "A4PAuditSink",
    "InMemoryIntentAuditSink",
    "JsonlIntentAuditSink",
]
