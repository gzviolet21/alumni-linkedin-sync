"""Builds the default async search client for the API."""

from __future__ import annotations

from ..search.client import DefaultSearchClient


def build_default_search_client() -> DefaultSearchClient:
    """Create the default async search client with providers and SQLite cache from env."""
    return DefaultSearchClient.from_env()
