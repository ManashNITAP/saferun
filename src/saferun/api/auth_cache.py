"""In-memory cache of API key lookups (SPEC 8.13).

Every request would otherwise hit Postgres to check its key. We cache a lookup
for ``ttl`` seconds (30 s by default). Trade-off, documented on purpose: a revoked
key keeps working for up to 30 s in each API process. Only successful lookups
are cached, so a revoked key is never "stuck" valid beyond the TTL.
"""

from __future__ import annotations

import time
import uuid
from dataclasses import dataclass


@dataclass(frozen=True)
class KeyInfo:
    """What a request needs to know about its API key (no ORM object)."""

    id: uuid.UUID
    name: str
    prefix: str
    rate_per_minute: int
    max_concurrent: int


class AuthCache:
    def __init__(self, ttl_seconds: float, max_entries: int = 10_000) -> None:
        self.ttl = ttl_seconds
        self.max_entries = max_entries
        self._data: dict[str, tuple[KeyInfo, float]] = {}

    def get(self, key_hash: str) -> KeyInfo | None:
        hit = self._data.get(key_hash)
        if hit is None:
            return None
        info, expires = hit
        if time.monotonic() >= expires:
            self._data.pop(key_hash, None)
            return None
        return info

    def put(self, key_hash: str, info: KeyInfo) -> None:
        if len(self._data) >= self.max_entries:
            self._data.clear()  # crude but bounded; entries are cheap to reload
        self._data[key_hash] = (info, time.monotonic() + self.ttl)

    def clear(self) -> None:
        self._data.clear()
