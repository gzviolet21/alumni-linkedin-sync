"""Search provider contract.

CONTRACT FILE. Owned by the search workstream (Gemini); core code depends only
on what is defined here.

A SearchResult is a plain dict normalized to these keys:
    link:     str  (required)
    title:    str  (required)
    snippet:  str  (required, may be "")
    provider: str  (required, e.g. "serpapi")
Provider-specific metadata MUST be passed through untouched under its
original key, because core extraction reads it:
    pagemap      (Google CSE: metatags / person / hcard)
    rich_snippet (SerpAPI)
"""

from __future__ import annotations

from typing import Any, Protocol, runtime_checkable

SearchResult = dict[str, Any]


@runtime_checkable
class SearchProvider(Protocol):
    name: str

    def is_configured(self) -> bool:
        """True when the required credentials are present."""
        ...

    async def search(self, query: str, *, num: int = 5) -> list[SearchResult]:
        """Return normalized results; [] on no results. Retry 429/5xx internally."""
        ...


class SearchClient(Protocol):
    """What core/API call. Tries providers in order, with caching."""

    async def search(self, query: str, *, num: int = 5) -> list[SearchResult]: ...

    def configured_providers(self) -> list[str]: ...
