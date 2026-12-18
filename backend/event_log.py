"""Thread-safe in-memory ring buffer for real-time console log events."""

from __future__ import annotations

import threading
from collections import deque
from datetime import datetime
from typing import Any


class EventLog:
    """Stores recent ADS-B, VHF, WDGWars, and system events for the GUI console."""

    def __init__(self, maxlen: int = 300) -> None:
        self._lock = threading.Lock()
        self._entries: deque[dict[str, Any]] = deque(maxlen=maxlen)
        self._next_id = 1

    def add(self, category: str, message: str, level: str = "info") -> dict[str, Any]:
        ts = datetime.now().strftime("%H:%M:%S.%f")[:-3]
        with self._lock:
            entry = {
                "id": self._next_id,
                "ts": ts,
                "category": category,
                "level": level,
                "message": str(message),
            }
            self._next_id += 1
            self._entries.append(entry)
            return entry

    def recent(self, limit: int = 100) -> list[dict[str, Any]]:
        with self._lock:
            items = list(self._entries)
        return items[-limit:] if limit > 0 else items

    def since(self, last_id: int, limit: int = 50) -> list[dict[str, Any]]:
        with self._lock:
            items = [e for e in self._entries if e["id"] > last_id]
        return items[-limit:] if limit > 0 else items

    def latest_id(self) -> int:
        with self._lock:
            return self._next_id - 1

    def clear(self) -> None:
        with self._lock:
            self._entries.clear()
