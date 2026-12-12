"""Shared async HTTP retry and result-normalization helpers for search providers."""

from __future__ import annotations

import asyncio
import random
from collections.abc import Awaitable, Callable
from typing import Any

import httpx

from .base import SearchResult

SleepFn = Callable[[float], Awaitable[None]]
RETRYABLE_EXHAUSTED_ATTR = "_search_retries_exhausted"


def is_retryable_status(status_code: int) -> bool:
    """Return True for HTTP 429 and 5xx responses."""
    return status_code == 429 or 500 <= status_code < 600


def compute_backoff(attempt: int, *, base_delay: float = 1.0, max_delay: float = 30.0) -> float:
    """Exponential backoff with jitter; returns 0.0 when base_delay <= 0."""
    if base_delay <= 0:
        return 0.0
    return min(base_delay * (2**attempt), max_delay) + random.uniform(0.1, 0.5)


def mark_retries_exhausted(exc: BaseException) -> None:
    """Tag an exception so DefaultSearchClient does not double-retry it."""
    setattr(exc, RETRYABLE_EXHAUSTED_ATTR, True)


def retries_exhausted(exc: BaseException) -> bool:
    """Return True when the underlying provider already exhausted its retries."""
    return bool(getattr(exc, RETRYABLE_EXHAUSTED_ATTR, False))


def raise_for_status_or_mark(response: httpx.Response) -> None:
    """Call response.raise_for_status(), preserving any retry-exhausted marker."""
    try:
        response.raise_for_status()
    except httpx.HTTPStatusError as exc:
        if getattr(response, RETRYABLE_EXHAUSTED_ATTR, False):
            mark_retries_exhausted(exc)
        raise


def normalize_search_result(
    item: dict[str, Any],
    *,
    provider: str,
    link_keys: tuple[str, ...] = ("link",),
    snippet_keys: tuple[str, ...] = ("snippet",),
    fallback_snippet: str = "",
) -> SearchResult:
    """Normalize a raw provider item to the SearchResult contract."""
    link = ""
    for key in link_keys:
        val = item.get(key)
        if val:
            link = str(val)
            break

    snippet = ""
    for key in snippet_keys:
        val = item.get(key)
        if val:
            snippet = str(val)
            break
    if not snippet and fallback_snippet:
        snippet = fallback_snippet

    normalized: SearchResult = {
        "link": link,
        "title": str(item.get("title") or ""),
        "snippet": snippet,
        "provider": provider,
    }
    for passthrough_key in ("pagemap", "rich_snippet"):
        if passthrough_key in item and item[passthrough_key] is not None:
            normalized[passthrough_key] = item[passthrough_key]
    return normalized


async def get_with_retry(
    url: str,
    *,
    params: dict[str, Any] | None = None,
    headers: dict[str, str] | None = None,
    client: httpx.AsyncClient | None = None,
    timeout: float = 30.0,
    max_retries: int = 3,
    base_delay: float = 1.0,
    sleep: SleepFn = asyncio.sleep,
) -> httpx.Response:
    """Perform an async GET request, retrying 429/5xx and transport errors."""

    async def _send(active_client: httpx.AsyncClient) -> httpx.Response:
        attempt = 0
        while True:
            try:
                response = await active_client.get(url, params=params, headers=headers)
            except httpx.TransportError as exc:
                if attempt >= max_retries:
                    mark_retries_exhausted(exc)
                    raise
                await sleep(compute_backoff(attempt, base_delay=base_delay))
                attempt += 1
                continue

            if is_retryable_status(response.status_code):
                if attempt < max_retries:
                    await sleep(compute_backoff(attempt, base_delay=base_delay))
                    attempt += 1
                    continue
                setattr(response, RETRYABLE_EXHAUSTED_ATTR, True)
            return response

    if client is not None:
        return await _send(client)
    async with httpx.AsyncClient(timeout=timeout) as owned_client:
        return await _send(owned_client)
