"""Async Brave Web Search API provider."""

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

BRAVE_SEARCH_ENDPOINT = "https://api.search.brave.com/res/v1/web/search"


class BraveSearchProvider:
    """SearchProvider backed by Brave Search REST API."""

    name: str = "brave"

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
        return os.getenv("BRAVE_SEARCH_API_KEY", "").strip()

    def is_configured(self) -> bool:
        """True when BRAVE_SEARCH_API_KEY is present."""
        return bool(self._resolve_api_key())

    async def search(self, query: str, *, num: int = 5) -> list[SearchResult]:
        """Query Brave Search and return normalized SearchResult dicts."""
        api_key = self._resolve_api_key()
        if not api_key:
            return []

        clamped_num = max(1, min(num, 20))
        response = await get_with_retry(
            BRAVE_SEARCH_ENDPOINT,
            params={"q": query, "count": clamped_num},
            headers={
                "Accept": "application/json",
                "X-Subscription-Token": api_key,
            },
            client=self._client,
            timeout=self._timeout,
            max_retries=self._max_retries,
            base_delay=self._base_delay,
            sleep=self._sleep,
        )
        raise_for_status_or_mark(response)

        payload = response.json()
        web = payload.get("web")
        raw_results = web.get("results", []) if isinstance(web, dict) else []
        if not isinstance(raw_results, list):
            return []

        normalized: list[SearchResult] = []
        for item in raw_results:
            if not isinstance(item, dict):
                continue
            extra = item.get("extra_snippets")
            fallback_snippet = ""
            if isinstance(extra, list) and extra:
                fallback_snippet = str(extra[0] or "")
            normalized.append(
                normalize_search_result(
                    item,
                    provider=self.name,
                    link_keys=("url", "link"),
                    snippet_keys=("description", "snippet"),
                    fallback_snippet=fallback_snippet,
                )
            )
        return normalized
