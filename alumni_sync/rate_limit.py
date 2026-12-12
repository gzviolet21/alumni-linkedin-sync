"""Per-API-key sliding-window rate limiter FastAPI dependency."""

from __future__ import annotations

import hashlib
import math
import threading
import time
from collections import deque
from collections.abc import Callable

from fastapi import Depends, HTTPException, Response, status

from .api.auth import require_api_key
from .config import env_float, env_int

DEFAULT_RATE_LIMIT_PER_MINUTE = 60
DEFAULT_WINDOW_SECONDS = 60.0
_PRUNE_THRESHOLD = 1000


def _bucket_key(api_key: str) -> str:
    """Hash API keys before storing in memory."""
    return hashlib.sha256(api_key.encode()).hexdigest()[:16]


class RateLimiter:
    """In-memory per-key sliding-window rate limiter usable with create_app(rate_limiter=...)."""

    def __init__(
        self,
        limit: int | None = None,
        window_seconds: float | None = None,
        *,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.limit = (
            int(limit)
            if limit is not None
            else env_int("RATE_LIMIT_PER_MINUTE", DEFAULT_RATE_LIMIT_PER_MINUTE)
        )
        self.window_seconds = (
            float(window_seconds)
            if window_seconds is not None
            else env_float("RATE_LIMIT_WINDOW_SECONDS", DEFAULT_WINDOW_SECONDS)
        )
        self._clock = clock
        self._lock = threading.Lock()
        self._buckets: dict[str, deque[float]] = {}

    @classmethod
    def from_env(cls) -> RateLimiter:
        """Build a RateLimiter configured from environment variables."""
        return cls(
            limit=env_int("RATE_LIMIT_PER_MINUTE", DEFAULT_RATE_LIMIT_PER_MINUTE),
            window_seconds=env_float("RATE_LIMIT_WINDOW_SECONDS", DEFAULT_WINDOW_SECONDS),
        )

    def check(self, api_key: str) -> tuple[bool, int, int, int]:
        """Record a request if allowed; return (allowed, remaining, reset_s, retry_after_s)."""
        if self.limit <= 0 or self.window_seconds <= 0:
            return True, max(self.limit, 0), 0, 0

        key_hash = _bucket_key(api_key)
        now = self._clock()
        cutoff = now - self.window_seconds

        with self._lock:
            bucket = self._buckets.get(key_hash)
            if bucket is None:
                bucket = deque()
                self._buckets[key_hash] = bucket

            while bucket and bucket[0] <= cutoff:
                bucket.popleft()

            if len(bucket) >= self.limit:
                retry_after = max(1, math.ceil(bucket[0] + self.window_seconds - now))
                return False, 0, retry_after, retry_after

            bucket.append(now)
            remaining = max(0, self.limit - len(bucket))
            reset_seconds = max(1, math.ceil(bucket[0] + self.window_seconds - now))

            if len(self._buckets) > _PRUNE_THRESHOLD:
                stale = [
                    k
                    for k, dq in self._buckets.items()
                    if not dq or dq[-1] <= cutoff
                ]
                for k in stale:
                    del self._buckets[k]

            return True, remaining, reset_seconds, 0

    def reset(self) -> None:
        """Clear all recorded rate-limit buckets."""
        with self._lock:
            self._buckets.clear()

    async def __call__(
        self,
        response: Response,
        api_key: str = Depends(require_api_key),
    ) -> None:
        """FastAPI dependency that enforces per-key limits and emits X-RateLimit-* headers."""
        if self.limit <= 0 or self.window_seconds <= 0:
            return

        allowed, remaining, reset_seconds, retry_after = self.check(api_key)
        base_headers = {
            "X-RateLimit-Limit": str(self.limit),
            "X-RateLimit-Remaining": str(remaining),
            "X-RateLimit-Reset": str(reset_seconds),
        }
        for header, value in base_headers.items():
            response.headers[header] = value

        if not allowed:
            raise HTTPException(
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                detail="Rate limit exceeded. Try again later.",
                headers={**base_headers, "Retry-After": str(retry_after)},
            )


def build_rate_limiter(
    *,
    limit: int | None = None,
    window_seconds: float | None = None,
) -> RateLimiter:
    """Create a RateLimiter configured from environment variables."""
    return RateLimiter(limit=limit, window_seconds=window_seconds)
