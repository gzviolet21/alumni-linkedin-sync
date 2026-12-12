"""Async SerpAPI search provider."""

from __future__ import annotations

import asyncio
import os

import httpx

from ._http import (
    SleepFn,
    get_with_retry,
    normalize_search_result,
    raise_for_status_or_mark,
)
from .base import SearchResult

SERPAPI_ENDPOINT = "https://serpapi.com/search.json"


class SerpApiProvider:
    """SearchProvider backed by SerpAPI's Google JSON endpoint."""

    name: str = "serpapi"

    def __init__(
        self,
        api_key: str | None = None,
        *,
        client: httpx.AsyncClient | None = None,
        timeout: float = 30.0,
        max_retries: int = 3,
        base_delay: float = 1.0,
        sleep: SleepFn = asyncio.sleep,
    ) -> None:
        self._api_key = api_key
        self._client = client
        self._timeout = timeout
        self._max_retries = max_retries
        self._base_delay = base_delay
        self._sleep = sleep

    def _resolve_api_key(self) -> str:
        if self._api_key is not None:
            return self._api_key.strip()
        return os.getenv("SERPAPI_API_KEY", "").strip()

    def is_configured(self) -> bool:
        """True when SERPAPI_API_KEY is present."""
        return bool(self._resolve_api_key())

    async def search(self, query: str, *, num: int = 5) -> list[SearchResult]:
        """Query SerpAPI and return normalized SearchResult dicts."""
        api_key = self._resolve_api_key()
        if not api_key:
            return []

        response = await get_with_retry(
            SERPAPI_ENDPOINT,
            params={"engine": "google", "q": query, "api_key": api_key, "num": num},
            client=self._client,
            timeout=self._timeout,
            max_retries=self._max_retries,
            base_delay=self._base_delay,
            sleep=self._sleep,
        )
        raise_for_status_or_mark(response)

        payload = response.json()
        organic = payload.get("organic_results", [])
        if not isinstance(organic, list):
            return []

        return [
            normalize_search_result(item, provider=self.name)
            for item in organic
            if isinstance(item, dict)
        ]
