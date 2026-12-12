"""Default async search client with provider fallback, retry, and caching."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Sequence

import httpx

from ._http import SleepFn, compute_backoff, is_retryable_status, retries_exhausted
from .base import SearchProvider, SearchResult
from .brave import BraveSearchProvider
from .cache import SearchCache
from .google_cse import GoogleCSEProvider
from .serpapi import SerpApiProvider

logger = logging.getLogger(__name__)


def _is_retryable_exception(exc: BaseException) -> bool:
    if retries_exhausted(exc):
        return False
    if isinstance(exc, httpx.HTTPStatusError):
        return is_retryable_status(exc.response.status_code)
    return isinstance(exc, httpx.TransportError)


class DefaultSearchClient:
    """Tries configured search providers in order, with retries and TTL caching."""

    def __init__(
        self,
        providers: Sequence[SearchProvider] | None = None,
        cache: SearchCache | None = None,
        *,
        max_retries: int = 3,
        base_delay: float = 1.0,
        sleep: SleepFn = asyncio.sleep,
    ) -> None:
        self.providers: list[SearchProvider] = (
            list(providers)
            if providers is not None
            else [
                SerpApiProvider(),
                GoogleCSEProvider(),
                BraveSearchProvider(),
            ]
        )
        self.cache = cache
        self.max_retries = max_retries
        self.base_delay = base_delay
        self._sleep = sleep

    @classmethod
    def from_env(cls) -> DefaultSearchClient:
        """Construct the default provider chain and SQLite cache from env vars."""
        return cls(
            providers=[
                SerpApiProvider(),
                GoogleCSEProvider(),
                BraveSearchProvider(),
            ],
            cache=SearchCache.from_env(),
        )

    def configured_providers(self) -> list[str]:
        """Return names of configured providers in fallback order."""
        return [p.name for p in self.providers if p.is_configured()]

    async def _call_with_retry(
        self, provider: SearchProvider, query: str, *, num: int
    ) -> list[SearchResult]:
        attempt = 0
        while True:
            try:
                return await provider.search(query, num=num)
            except Exception as exc:
                if attempt < self.max_retries and _is_retryable_exception(exc):
                    await self._sleep(
                        compute_backoff(attempt, base_delay=self.base_delay)
                    )
                    attempt += 1
                    continue
                raise

    async def search(self, query: str, *, num: int = 5) -> list[SearchResult]:
        """Search configured providers in order, returning the first non-empty hit."""
        active = [p for p in self.providers if p.is_configured()]
        if not active:
            return []

        had_success = False
        last_error: Exception | None = None

        for provider in active:
            if self.cache is not None:
                cached = await self.cache.get(provider.name, query, num)
                if cached is not None:
                    had_success = True
                    if cached:
                        return cached
                    continue

            try:
                results = await self._call_with_retry(provider, query, num=num)
            except Exception as exc:  # noqa: BLE001 - fall back to next configured provider
                logger.warning(
                    "Search provider '%s' failed for query %r: %s",
                    provider.name,
                    query,
                    exc,
                )
                last_error = exc
                continue

            had_success = True
            if self.cache is not None:
                await self.cache.set(provider.name, query, num, results)
            if results:
                return results

        if not had_success and last_error is not None:
            raise last_error
        return []
