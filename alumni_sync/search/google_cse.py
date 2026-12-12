"""Async Google Custom Search JSON API provider."""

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

GOOGLE_CSE_ENDPOINT = "https://www.googleapis.com/customsearch/v1"


class GoogleCSEProvider:
    """SearchProvider backed by Google Custom Search JSON API."""

    name: str = "google_cse"

    def __init__(
        self,
        api_key: str | None = None,
        cx: str | None = None,
        *,
        client: httpx.AsyncClient | None = None,
        timeout: float = 30.0,
        max_retries: int = 3,
        base_delay: float = 1.0,
        sleep: SleepFn = asyncio.sleep,
    ) -> None:
        self._api_key = api_key
        self._cx = cx
        self._client = client
        self._timeout = timeout
        self._max_retries = max_retries
        self._base_delay = base_delay
        self._sleep = sleep

    def _resolve_credentials(self) -> tuple[str, str]:
        api_key = (
            self._api_key.strip()
            if self._api_key is not None
            else os.getenv("GOOGLE_SEARCH_API_KEY", "").strip()
        )
        cx = (
            self._cx.strip()
            if self._cx is not None
            else os.getenv("GOOGLE_SEARCH_CX", "").strip()
        )
        return api_key, cx

    def is_configured(self) -> bool:
        """True when both GOOGLE_SEARCH_API_KEY and GOOGLE_SEARCH_CX are set."""
        api_key, cx = self._resolve_credentials()
        return bool(api_key and cx)

    async def search(self, query: str, *, num: int = 5) -> list[SearchResult]:
        """Query Google CSE and return normalized SearchResult dicts."""
        api_key, cx = self._resolve_credentials()
        if not api_key or not cx:
            return []

        clamped_num = max(1, min(num, 10))
        response = await get_with_retry(
            GOOGLE_CSE_ENDPOINT,
            params={"q": query, "key": api_key, "cx": cx, "num": clamped_num},
            client=self._client,
            timeout=self._timeout,
            max_retries=self._max_retries,
            base_delay=self._base_delay,
            sleep=self._sleep,
        )
        if response.status_code == 403:
            try:
                message = response.json()["error"]["message"]
            except (ValueError, KeyError, TypeError):
                message = response.text[:500]
            raise RuntimeError(
                "Google Custom Search returned 403 Forbidden. "
                "Check that the Custom Search API is enabled for this key, "
                "the API key restrictions allow customsearch.googleapis.com, "
                f"and GOOGLE_SEARCH_CX is correct. Google message: {message}"
            )
        raise_for_status_or_mark(response)

        payload = response.json()
        items = payload.get("items", [])
        if not isinstance(items, list):
            return []

        return [
            normalize_search_result(item, provider=self.name)
            for item in items
            if isinstance(item, dict)
        ]
