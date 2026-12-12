import asyncio
import os
import unittest
from unittest.mock import patch

import httpx

from alumni_sync.core.extract import extract_profile_fields
from alumni_sync.search.base import SearchProvider
from alumni_sync.search.brave import BraveSearchProvider
from alumni_sync.search.google_cse import GoogleCSEProvider
from alumni_sync.search.serpapi import SerpApiProvider


async def _no_sleep(_seconds: float) -> None:
    return None


class SerpApiProviderTests(unittest.TestCase):
    def test_protocol_and_configuration(self) -> None:
        with patch.dict(os.environ, {"SERPAPI_API_KEY": ""}, clear=False):
            provider = SerpApiProvider()
            self.assertIsInstance(provider, SearchProvider)
            self.assertFalse(provider.is_configured())
            self.assertEqual(asyncio.run(provider.search("Budi Santoso")), [])

        with patch.dict(os.environ, {"SERPAPI_API_KEY": "secret-key"}, clear=False):
            provider = SerpApiProvider()
            self.assertTrue(provider.is_configured())

    def test_normalizes_results_and_preserves_rich_snippet(self) -> None:
        seen: list[httpx.Request] = []
        rich = {"top": {"extensions": ["Jakarta, Indonesia", "Process Engineer", "Pertamina"]}}

        def handler(request: httpx.Request) -> httpx.Response:
            seen.append(request)
            return httpx.Response(
                200,
                json={
                    "organic_results": [
                        {
                            "link": "https://www.linkedin.com/in/budi-santoso/",
                            "title": "Budi Santoso - Process Engineer | LinkedIn",
                            "snippet": None,
                            "rich_snippet": rich,
                            "position": 1,
                        }
                    ]
                },
            )

        async def run() -> list[dict]:
            async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
                p = SerpApiProvider(api_key="serp-key", client=client, base_delay=0, sleep=_no_sleep)
                return await p.search("site:linkedin.com/in Budi", num=7)

        results = asyncio.run(run())
        self.assertEqual(len(seen), 1)
        self.assertEqual(seen[0].url.host, "serpapi.com")
        self.assertEqual(seen[0].url.path, "/search.json")
        self.assertEqual(seen[0].url.params["engine"], "google")
        self.assertEqual(seen[0].url.params["api_key"], "serp-key")
        self.assertEqual(seen[0].url.params["num"], "7")
        self.assertEqual(
            results,
            [
                {
                    "link": "https://www.linkedin.com/in/budi-santoso/",
                    "title": "Budi Santoso - Process Engineer | LinkedIn",
                    "snippet": "",
                    "provider": "serpapi",
                    "rich_snippet": rich,
                }
            ],
        )

    def test_retries_429_and_503_then_succeeds(self) -> None:
        statuses = [429, 503, 200]
        delays: list[float] = []

        async def record_sleep(seconds: float) -> None:
            delays.append(seconds)

        def handler(_request: httpx.Request) -> httpx.Response:
            code = statuses.pop(0)
            if code == 200:
                return httpx.Response(
                    200,
                    json={"organic_results": [{"link": "https://linkedin.com/in/a", "title": "A"}]},
                )
            return httpx.Response(code, json={"error": "rate limited"})

        async def run() -> list[dict]:
            async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
                p = SerpApiProvider(api_key="k", client=client, base_delay=0.5, sleep=record_sleep)
                return await p.search("query")

        results = asyncio.run(run())
        self.assertEqual(len(results), 1)
        self.assertEqual(len(delays), 2)
        self.assertGreater(delays[1], delays[0])

    def test_persistent_500_stops_after_max_retries(self) -> None:
        attempts = 0

        def handler(_request: httpx.Request) -> httpx.Response:
            nonlocal attempts
            attempts += 1
            return httpx.Response(500, text="server error")

        async def run() -> None:
            async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
                p = SerpApiProvider(api_key="k", client=client, max_retries=3, base_delay=0, sleep=_no_sleep)
                await p.search("query")

        with self.assertRaises(httpx.HTTPStatusError) as ctx:
            asyncio.run(run())
        self.assertEqual(attempts, 4)
        self.assertTrue(getattr(ctx.exception, "_search_retries_exhausted", False))

    def test_non_retryable_401_raises_immediately(self) -> None:
        attempts = 0

        def handler(_request: httpx.Request) -> httpx.Response:
            nonlocal attempts
            attempts += 1
            return httpx.Response(401, text="unauthorized")

        async def run() -> None:
            async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
                p = SerpApiProvider(api_key="bad", client=client, base_delay=0, sleep=_no_sleep)
                await p.search("query")

        with self.assertRaises(httpx.HTTPStatusError):
            asyncio.run(run())
        self.assertEqual(attempts, 1)


class GoogleCSEProviderTests(unittest.TestCase):
    def test_requires_both_api_key_and_cx(self) -> None:
        with patch.dict(os.environ, {"GOOGLE_SEARCH_API_KEY": "k", "GOOGLE_SEARCH_CX": ""}, clear=False):
            p = GoogleCSEProvider()
            self.assertFalse(p.is_configured())
            self.assertEqual(asyncio.run(p.search("q")), [])

        with patch.dict(os.environ, {"GOOGLE_SEARCH_API_KEY": "k", "GOOGLE_SEARCH_CX": "cx"}, clear=False):
            p = GoogleCSEProvider()
            self.assertTrue(p.is_configured())

    def test_normalizes_and_preserves_pagemap_for_core_extraction(self) -> None:
        seen: list[httpx.Request] = []
        pagemap = {
            "metatags": [
                {
                    "og:title": "Budi Santoso - Process Engineer - Pertamina | LinkedIn",
                    "og:description": "Location: Jakarta · Experience: Pertamina",
                }
            ],
            "person": [{"role": "Process Engineer", "org": "Pertamina", "location": "Jakarta"}],
        }

        def handler(request: httpx.Request) -> httpx.Response:
            seen.append(request)
            return httpx.Response(
                200,
                json={
                    "items": [
                        {
                            "link": "https://www.linkedin.com/in/budi-santoso/",
                            "title": "Budi Santoso | LinkedIn",
                            "snippet": "Jakarta",
                            "pagemap": pagemap,
                        }
                    ]
                },
            )

        async def run() -> list[dict]:
            async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
                p = GoogleCSEProvider(api_key="gk", cx="gcx", client=client, base_delay=0, sleep=_no_sleep)
                return await p.search("Budi", num=25)

        results = asyncio.run(run())
        self.assertEqual(seen[0].url.params["cx"], "gcx")
        self.assertEqual(seen[0].url.params["num"], "10")
        self.assertEqual(results[0]["provider"], "google_cse")
        self.assertEqual(results[0]["pagemap"], pagemap)

        fields = extract_profile_fields(results[0])
        self.assertEqual(fields.company, "Pertamina")
        self.assertEqual(fields.role, "Process Engineer")
        self.assertEqual(fields.location, "Jakarta")

    def test_403_raises_descriptive_runtime_error(self) -> None:
        def json_handler(_request: httpx.Request) -> httpx.Response:
            return httpx.Response(403, json={"error": {"message": "API disabled"}})

        def text_handler(_request: httpx.Request) -> httpx.Response:
            return httpx.Response(403, text="Forbidden plain text")

        async def run(handler) -> None:
            async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
                p = GoogleCSEProvider(api_key="gk", cx="gcx", client=client, base_delay=0, sleep=_no_sleep)
                await p.search("q")

        with self.assertRaises(RuntimeError) as ctx_json:
            asyncio.run(run(json_handler))
        self.assertIn("API disabled", str(ctx_json.exception))

        with self.assertRaises(RuntimeError) as ctx_text:
            asyncio.run(run(text_handler))
        self.assertIn("Forbidden plain text", str(ctx_text.exception))

    def test_retries_429_and_succeeds(self) -> None:
        calls = 0

        def handler(_request: httpx.Request) -> httpx.Response:
            nonlocal calls
            calls += 1
            if calls == 1:
                return httpx.Response(429)
            return httpx.Response(200, json={"items": []})

        async def run() -> list[dict]:
            async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
                p = GoogleCSEProvider(api_key="gk", cx="gcx", client=client, base_delay=0, sleep=_no_sleep)
                return await p.search("q")

        self.assertEqual(asyncio.run(run()), [])
        self.assertEqual(calls, 2)


class BraveSearchProviderTests(unittest.TestCase):
    def test_configuration_and_unconfigured_short_circuit(self) -> None:
        with patch.dict(os.environ, {"BRAVE_SEARCH_API_KEY": ""}, clear=False):
            p = BraveSearchProvider()
            self.assertIsInstance(p, SearchProvider)
            self.assertFalse(p.is_configured())
            self.assertEqual(asyncio.run(p.search("q")), [])

        with patch.dict(os.environ, {"BRAVE_SEARCH_API_KEY": "bk"}, clear=False):
            self.assertTrue(BraveSearchProvider().is_configured())

    def test_normalizes_brave_fields_and_headers(self) -> None:
        seen: list[httpx.Request] = []

        def handler(request: httpx.Request) -> httpx.Response:
            seen.append(request)
            return httpx.Response(
                200,
                json={
                    "web": {
                        "results": [
                            {
                                "url": "https://www.linkedin.com/in/siti/",
                                "title": "Siti - Data Analyst | LinkedIn",
                                "description": "Experience: Gojek",
                            },
                            {
                                "url": "https://www.linkedin.com/in/ali/",
                                "title": "Ali | LinkedIn",
                                "description": "",
                                "extra_snippets": ["Fallback snippet"],
                            },
                        ]
                    }
                },
            )

        async def run() -> list[dict]:
            async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
                p = BraveSearchProvider(api_key="brave-key", client=client, base_delay=0, sleep=_no_sleep)
                return await p.search("Siti", num=5)

        results = asyncio.run(run())
        self.assertEqual(seen[0].url.host, "api.search.brave.com")
        self.assertEqual(seen[0].url.params["count"], "5")
        self.assertEqual(seen[0].headers["X-Subscription-Token"], "brave-key")
        self.assertEqual(results[0]["link"], "https://www.linkedin.com/in/siti/")
        self.assertEqual(results[0]["snippet"], "Experience: Gojek")
        self.assertEqual(results[0]["provider"], "brave")
        self.assertEqual(results[1]["snippet"], "Fallback snippet")

    def test_strips_html_tags_and_unescapes_entities(self) -> None:
        def handler(_request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                200,
                json={
                    "web": {
                        "results": [
                            {
                                "url": "https://www.linkedin.com/in/budi/",
                                "title": "<strong>Budi</strong> &amp; Santoso | LinkedIn",
                                "description": (
                                    "<em>Process Engineer</em> at R&amp;D &lt;Jakarta&gt; "
                                    "&quot;Pertamina&quot;"
                                ),
                            }
                        ]
                    }
                },
            )

        async def run() -> list[dict]:
            async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
                p = BraveSearchProvider(api_key="bk", client=client, base_delay=0, sleep=_no_sleep)
                return await p.search("Budi")

        results = asyncio.run(run())
        self.assertEqual(results[0]["title"], "Budi & Santoso | LinkedIn")
        self.assertEqual(
            results[0]["snippet"],
            'Process Engineer at R&D <Jakarta> "Pertamina"',
        )

    def test_retries_transport_error_and_502(self) -> None:
        calls = 0

        def handler(request: httpx.Request) -> httpx.Response:
            nonlocal calls
            calls += 1
            if calls == 1:
                raise httpx.ConnectError("network down", request=request)
            if calls == 2:
                return httpx.Response(502)
            return httpx.Response(200, json={"web": {"results": []}})

        async def run() -> list[dict]:
            async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
                p = BraveSearchProvider(api_key="bk", client=client, base_delay=0, sleep=_no_sleep)
                return await p.search("q")

        self.assertEqual(asyncio.run(run()), [])
        self.assertEqual(calls, 3)


if __name__ == "__main__":
    unittest.main()
