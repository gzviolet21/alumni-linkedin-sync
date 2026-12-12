import asyncio
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import httpx

from alumni_sync.api.search_backend import build_default_search_client
from alumni_sync.search.base import SearchResult
from alumni_sync.search.cache import SearchCache
from alumni_sync.search.client import DefaultSearchClient
from alumni_sync.search.google_cse import GoogleCSEProvider
from alumni_sync.search.serpapi import SerpApiProvider


class FakeProvider:
    def __init__(
        self,
        name: str,
        *,
        configured: bool = True,
        responses: list[list[SearchResult] | Exception] | None = None,
    ) -> None:
        self.name = name
        self._configured = configured
        self._responses = list(responses or [[]])
        self.calls: list[tuple[str, int]] = []

    def is_configured(self) -> bool:
        return self._configured

    async def search(self, query: str, *, num: int = 5) -> list[SearchResult]:
        self.calls.append((query, num))
        idx = min(len(self.calls) - 1, len(self._responses) - 1)
        outcome = self._responses[idx]
        if isinstance(outcome, Exception):
            raise outcome
        return outcome


def _http_status_error(status_code: int) -> httpx.HTTPStatusError:
    req = httpx.Request("GET", "https://example.com/search")
    resp = httpx.Response(status_code, request=req)
    return httpx.HTTPStatusError(f"HTTP {status_code}", request=req, response=resp)


async def _no_sleep(_seconds: float) -> None:
    return None


class DefaultSearchClientTests(unittest.TestCase):
    def test_configured_providers_preserves_order_and_filters(self) -> None:
        client = DefaultSearchClient(
            providers=[
                FakeProvider("serpapi", configured=False),
                FakeProvider("google_cse", configured=True),
                FakeProvider("brave", configured=True),
            ]
        )
        self.assertEqual(client.configured_providers(), ["google_cse", "brave"])

    def test_returns_empty_when_no_provider_configured(self) -> None:
        client = DefaultSearchClient(
            providers=[FakeProvider("serpapi", configured=False)]
        )
        self.assertEqual(asyncio.run(client.search("Budi")), [])

    def test_fallback_stops_at_first_non_empty(self) -> None:
        p1 = FakeProvider(
            "serpapi",
            responses=[[{"link": "https://linkedin.com/in/1", "title": "1", "snippet": "", "provider": "serpapi"}]],
        )
        p2 = FakeProvider("google_cse", responses=[[{"link": "u2", "title": "2", "snippet": "", "provider": "google_cse"}]])
        client = DefaultSearchClient(providers=[p1, p2], base_delay=0, sleep=_no_sleep)

        res = asyncio.run(client.search("Budi", num=5))
        self.assertEqual(res[0]["provider"], "serpapi")
        self.assertEqual(len(p1.calls), 1)
        self.assertEqual(len(p2.calls), 0)

    def test_falls_through_on_empty_or_error_and_raises_when_all_error(self) -> None:
        p1 = FakeProvider("serpapi", responses=[[]])
        p2 = FakeProvider("google_cse", responses=[RuntimeError("boom")])
        p3 = FakeProvider(
            "brave",
            responses=[[{"link": "https://linkedin.com/in/3", "title": "3", "snippet": "", "provider": "brave"}]],
        )
        client = DefaultSearchClient(providers=[p1, p2, p3], base_delay=0, sleep=_no_sleep)
        res = asyncio.run(client.search("Budi"))
        self.assertEqual(res[0]["provider"], "brave")

        failing = DefaultSearchClient(
            providers=[
                FakeProvider("serpapi", responses=[RuntimeError("first")]),
                FakeProvider("brave", responses=[RuntimeError("second")]),
            ],
            base_delay=0,
            sleep=_no_sleep,
        )
        with self.assertRaises(RuntimeError) as ctx:
            asyncio.run(failing.search("Budi"))
        self.assertEqual(str(ctx.exception), "second")

    def test_retries_429_and_5xx_with_exponential_backoff_up_to_3(self) -> None:
        delays: list[float] = []

        async def record_sleep(seconds: float) -> None:
            delays.append(seconds)

        flaky = FakeProvider(
            "custom",
            responses=[
                _http_status_error(429),
                _http_status_error(503),
                _http_status_error(500),
                [{"link": "https://linkedin.com/in/ok", "title": "OK", "snippet": "", "provider": "custom"}],
            ],
        )
        client = DefaultSearchClient(
            providers=[flaky],
            max_retries=3,
            base_delay=1.0,
            sleep=record_sleep,
        )

        results = asyncio.run(client.search("Budi"))
        self.assertEqual(len(results), 1)
        self.assertEqual(len(flaky.calls), 4)
        self.assertEqual(len(delays), 3)
        self.assertGreater(delays[1], delays[0])
        self.assertGreater(delays[2], delays[1])

    def test_does_not_retry_non_retryable_400_or_value_error(self) -> None:
        p1 = FakeProvider("serpapi", responses=[_http_status_error(400)])
        p2 = FakeProvider("brave", responses=[ValueError("bad")])
        client = DefaultSearchClient(providers=[p1, p2], max_retries=3, base_delay=0, sleep=_no_sleep)

        with self.assertRaises(ValueError):
            asyncio.run(client.search("Budi"))
        self.assertEqual(len(p1.calls), 1)
        self.assertEqual(len(p2.calls), 1)

    def test_does_not_double_retry_httpx_provider(self) -> None:
        http_calls = 0

        def handler(_request: httpx.Request) -> httpx.Response:
            nonlocal http_calls
            http_calls += 1
            return httpx.Response(503, text="busy")

        async def run() -> None:
            async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http_client:
                serp = SerpApiProvider(
                    api_key="k",
                    client=http_client,
                    max_retries=3,
                    base_delay=0,
                    sleep=_no_sleep,
                )
                client = DefaultSearchClient(
                    providers=[serp],
                    max_retries=3,
                    base_delay=0,
                    sleep=_no_sleep,
                )
                await client.search("Budi")

        with self.assertRaises(httpx.HTTPStatusError):
            asyncio.run(run())
        self.assertEqual(http_calls, 4)

    def test_cache_hit_miss_num_isolation_and_no_error_caching(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            cache = SearchCache(db_path=Path(tmpdir) / "search.sqlite", ttl_days=30)
            p1 = FakeProvider(
                "serpapi",
                responses=[
                    RuntimeError("transient failure"),
                    [{"link": "https://linkedin.com/in/budi", "title": "Budi", "snippet": "", "provider": "serpapi"}],
                    [{"link": "https://linkedin.com/in/budi10", "title": "Budi 10", "snippet": "", "provider": "serpapi"}],
                ],
            )
            p2 = FakeProvider("brave", responses=[[]])
            client = DefaultSearchClient(providers=[p1, p2], cache=cache, base_delay=0, sleep=_no_sleep)

            # First search: p1 errors, p2 returns [] -> p1 error NOT cached, p2 [] IS cached
            self.assertEqual(asyncio.run(client.search("Budi", num=5)), [])
            self.assertEqual(len(p1.calls), 1)
            self.assertEqual(len(p2.calls), 1)

            # Second search: p1 succeeds and caches result; subsequent hit skips p1
            res = asyncio.run(client.search("Budi", num=5))
            self.assertEqual(res[0]["link"], "https://linkedin.com/in/budi")
            self.assertEqual(len(p1.calls), 2)

            res_cached = asyncio.run(client.search("Budi", num=5))
            self.assertEqual(res_cached, res)
            self.assertEqual(len(p1.calls), 2)

            # Different num misses cache
            res_num10 = asyncio.run(client.search("Budi", num=10))
            self.assertEqual(res_num10[0]["link"], "https://linkedin.com/in/budi10")
            self.assertEqual(len(p1.calls), 3)

    def test_api_search_backend_uses_default_search_client(self) -> None:
        with (
            tempfile.TemporaryDirectory() as tmpdir,
            patch.dict(
                os.environ,
                {
                    "SERPAPI_API_KEY": "",
                    "GOOGLE_SEARCH_API_KEY": "",
                    "GOOGLE_SEARCH_CX": "",
                    "BRAVE_SEARCH_API_KEY": "brave-test",
                    "SEARCH_CACHE_PATH": str(Path(tmpdir) / "api.sqlite"),
                },
                clear=False,
            ),
        ):
            client = build_default_search_client()
            try:
                self.assertIsInstance(client, DefaultSearchClient)
                self.assertEqual(client.configured_providers(), ["brave"])
            finally:
                asyncio.run(client.aclose())

    def test_redacts_api_keys_and_omits_query_in_logs_and_errors(self) -> None:
        serp_secret = "super-secret-serp-key"
        google_secret = "super-secret-google-key"
        alumni_query = "Budi Santoso Universitas Indonesia"

        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.host == "serpapi.com":
                return httpx.Response(500, text="upstream down")
            return httpx.Response(400, text="bad request")

        async def run() -> None:
            async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http_client:
                serp = SerpApiProvider(
                    api_key=serp_secret,
                    client=http_client,
                    max_retries=0,
                    base_delay=0,
                    sleep=_no_sleep,
                )
                google = GoogleCSEProvider(
                    api_key=google_secret,
                    cx="cx-123",
                    client=http_client,
                    max_retries=0,
                    base_delay=0,
                    sleep=_no_sleep,
                )
                client = DefaultSearchClient(
                    providers=[serp, google],
                    max_retries=0,
                    base_delay=0,
                    sleep=_no_sleep,
                )
                with (
                    self.assertLogs("alumni_sync.search.client", level="WARNING") as log_ctx,
                    self.assertRaises(httpx.HTTPStatusError) as exc_ctx,
                ):
                    await client.search(alumni_query)

                raised = exc_ctx.exception
                log_output = "\n".join(log_ctx.output)

                self.assertNotIn(serp_secret, log_output)
                self.assertNotIn(google_secret, log_output)
                self.assertNotIn("Budi Santoso", log_output)
                self.assertIn("serpapi", log_output)
                self.assertIn("google_cse", log_output)
                self.assertIn("HTTPStatusError", log_output)
                self.assertIn("status=500", log_output)
                self.assertIn("status=400", log_output)

                self.assertNotIn(google_secret, str(raised))
                self.assertNotIn(google_secret, repr(raised))
                self.assertNotIn(google_secret, str(raised.request.url))
                self.assertIn("REDACTED", str(raised))

        asyncio.run(run())

    def test_from_env_shares_single_http_client_and_aclose(self) -> None:
        with (
            tempfile.TemporaryDirectory() as tmpdir,
            patch.dict(
                os.environ,
                {"SEARCH_CACHE_PATH": str(Path(tmpdir) / "shared.sqlite")},
                clear=False,
            ),
        ):
            client = DefaultSearchClient.from_env()
            shared_http = client._http_client
            self.assertIsInstance(shared_http, httpx.AsyncClient)
            self.assertFalse(shared_http.is_closed)
            for provider in client.providers:
                self.assertIs(provider._client, shared_http)  # type: ignore[attr-defined]

            asyncio.run(client.aclose())
            self.assertTrue(shared_http.is_closed)
            self.assertIsNone(client._http_client)

            # Idempotent second close
            asyncio.run(client.aclose())


if __name__ == "__main__":
    unittest.main()
