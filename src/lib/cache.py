"""In-memory TTL cache for provider availability windows.

Simple thread-safe cache with per-entry TTL, bounded capacity, and
explicit invalidation. Suitable for single-process deployments. Replace
with Redis for multi-process / production if needed.
"""

from __future__ import annotations

import threading
import time as _time
from typing import Any


class AvailabilityCache:
    """Bounded in-memory cache with per-entry TTL.

    Parameters
    ----------
    ttl_seconds:
        Time-to-live for each cache entry in seconds. Default 60.
    max_size:
        Maximum number of cached entries before expired pruning / eviction.
        Default 1024.
    """

    def __init__(self, *, ttl_seconds: float = 60.0, max_size: int = 1024) -> None:
        self._ttl = ttl_seconds
        self._max_size = max(max_size, 1)
        self._store: dict[str, tuple[float, Any]] = {}
        self._lock = threading.Lock()

    def get(self, key: str) -> Any | None:
        """Return cached value or ``None`` if missing / expired."""
        with self._lock:
            entry = self._store.get(key)
            if entry is None:
                return None
            expires_at, value = entry
            if _time.monotonic() > expires_at:
                del self._store[key]
                return None
            return value

    def set(self, key: str, value: Any) -> None:
        """Store a value with the configured TTL, enforcing max_size."""
        now = _time.monotonic()
        with self._lock:
            if key not in self._store and len(self._store) >= self._max_size:
                # Prune expired entries first
                expired_keys = [
                    k for k, (exp, _) in self._store.items() if now > exp
                ]
                for k in expired_keys:
                    del self._store[k]
                # If still at capacity, evict the oldest entry
                if len(self._store) >= self._max_size:
                    oldest_key = next(iter(self._store))
                    del self._store[oldest_key]

            self._store[key] = (now + self._ttl, value)

    def invalidate(self, key: str) -> None:
        """Remove a specific key from the cache."""
        with self._lock:
            self._store.pop(key, None)

    def invalidate_all(self) -> None:
        """Clear the entire cache."""
        with self._lock:
            self._store.clear()
