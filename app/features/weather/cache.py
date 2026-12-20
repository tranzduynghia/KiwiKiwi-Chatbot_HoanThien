"""Small concurrency-safe TTL cache for bounded weather payload DTOs."""

from __future__ import annotations

import asyncio
import time
from collections import OrderedDict
from typing import Callable, Generic, TypeVar

K = TypeVar("K")
V = TypeVar("V")


class BoundedTTLCache(Generic[K, V]):
    """An LRU cache with monotonic expiration and a hard entry limit."""

    def __init__(
        self,
        *,
        max_entries: int = 256,
        monotonic_fn: Callable[[], float] = time.monotonic,
    ) -> None:
        if max_entries < 1:
            raise ValueError("max_entries must be positive")
        self.max_entries = int(max_entries)
        self._monotonic = monotonic_fn
        self._items: OrderedDict[K, tuple[float, V]] = OrderedDict()
        self._lock = asyncio.Lock()

    def _purge_expired_locked(self, now: float) -> None:
        expired = [key for key, (expires_at, _) in self._items.items() if expires_at <= now]
        for key in expired:
            self._items.pop(key, None)

    async def get(self, key: K) -> V | None:
        async with self._lock:
            now = self._monotonic()
            self._purge_expired_locked(now)
            entry = self._items.get(key)
            if entry is None:
                return None
            self._items.move_to_end(key)
            return entry[1]

    async def set(self, key: K, value: V, *, ttl_seconds: float) -> None:
        if ttl_seconds <= 0:
            return
        async with self._lock:
            now = self._monotonic()
            self._purge_expired_locked(now)
            self._items.pop(key, None)
            self._items[key] = (now + float(ttl_seconds), value)
            while len(self._items) > self.max_entries:
                self._items.popitem(last=False)

    async def size(self) -> int:
        async with self._lock:
            self._purge_expired_locked(self._monotonic())
            return len(self._items)

    async def clear(self) -> int:
        async with self._lock:
            count = len(self._items)
            self._items.clear()
            return count
