"""Sliding-window in-memory rate limiter for admin routes and bad-signature floods.

IMPORTANT: Never apply HTTP 429 edge rate limiting to valid HMAC-signed Meta
POST /webhook deliveries (prevents 7-day Meta retry storms).
"""

from __future__ import annotations

import asyncio
import time
from collections import deque


class SlidingWindowRateLimiter:
    """Thread/async-safe per-key sliding-window counter."""

    def __init__(self, *, window_seconds: float = 60.0) -> None:
        self._window = window_seconds
        self._buckets: dict[str, deque[float]] = {}
        self._lock = asyncio.Lock()

    async def allow(self, key: str, limit: int) -> bool:
        now = time.monotonic()
        cutoff = now - self._window
        async with self._lock:
            dq = self._buckets.get(key)
            if dq is None:
                dq = deque()
                self._buckets[key] = dq
            while dq and dq[0] <= cutoff:
                dq.popleft()
            if len(dq) >= limit:
                return False
            dq.append(now)
            return True

    async def check_only(self, key: str, limit: int) -> bool:
        """Check whether key is currently below limit without consuming a slot."""
        now = time.monotonic()
        cutoff = now - self._window
        async with self._lock:
            dq = self._buckets.get(key)
            if dq is None:
                return True
            while dq and dq[0] <= cutoff:
                dq.popleft()
            return len(dq) < limit

    async def reset(self) -> None:
        """Clear all counters (used in tests)."""
        async with self._lock:
            self._buckets.clear()


edge_rate_limiter = SlidingWindowRateLimiter(window_seconds=60.0)
