"""Picks the search client the API uses.

Prefers `alumni_sync.search.client.DefaultSearchClient` (async, cached; built in
the search workstream). Until that exists, wraps the CLI's synchronous providers
in a thread so the API is usable today.
"""

from __future__ import annotations

import asyncio
from typing import Any


class LegacySearchClient:
    """Temporary adapter over sync_alumni_linkedin.run_search_query. Remove once DefaultSearchClient lands."""

    async def search(self, query: str, *, num: int = 5) -> list[dict[str, Any]]:
        import sync_alumni_linkedin as legacy

        return await asyncio.to_thread(legacy.run_search_query, query)

    def configured_providers(self) -> list[str]:
        import sync_alumni_linkedin as legacy

        return legacy.configured_search_providers()


def build_default_search_client() -> Any:
    try:
        from ..search.client import DefaultSearchClient  # type: ignore[import-not-found]
    except ImportError:
        return LegacySearchClient()
    return DefaultSearchClient.from_env() if hasattr(DefaultSearchClient, "from_env") else DefaultSearchClient()
