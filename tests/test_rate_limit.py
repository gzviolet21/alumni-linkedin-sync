import os
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient

from alumni_sync.api.app import create_app
from alumni_sync.jobs.store import JobStore
from alumni_sync.rate_limit import RateLimiter


class FakeClock:
    def __init__(self, initial: float = 100.0) -> None:
        self.now = initial

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


class FakeSearch:
    async def search(self, query: str, *, num: int = 5) -> list[dict]:
        return []

    def configured_providers(self) -> list[str]:
        return ["fake"]


class RateLimiterUnitTests(unittest.TestCase):
    def test_sliding_window_and_per_key_isolation(self) -> None:
        clock = FakeClock()
        limiter = RateLimiter(limit=2, window_seconds=60.0, clock=clock)

        allowed1, rem1, _, _ = limiter.check("key-a")
        allowed2, rem2, _, _ = limiter.check("key-a")
        allowed3, rem3, _, retry3 = limiter.check("key-a")
        self.assertTrue(allowed1)
        self.assertEqual(rem1, 1)
        self.assertTrue(allowed2)
        self.assertEqual(rem2, 0)
        self.assertFalse(allowed3)
        self.assertEqual(rem3, 0)
        self.assertEqual(retry3, 60)

        # Separate key has its own independent quota.
        allowed_b, rem_b, _, _ = limiter.check("key-b")
        self.assertTrue(allowed_b)
        self.assertEqual(rem_b, 1)

        # Advance past window: key-a is allowed again.
        clock.advance(60.0)
        allowed_after, rem_after, _, _ = limiter.check("key-a")
        self.assertTrue(allowed_after)
        self.assertEqual(rem_after, 1)

    def test_zero_limit_disables_rate_limiting(self) -> None:
        limiter = RateLimiter(limit=0, window_seconds=60.0)
        for _ in range(10):
            allowed, _, _, _ = limiter.check("key-a")
            self.assertTrue(allowed)

    def test_from_env_reads_settings(self) -> None:
        with patch.dict(
            os.environ,
            {"RATE_LIMIT_PER_MINUTE": "15", "RATE_LIMIT_WINDOW_SECONDS": "30"},
            clear=False,
        ):
            limiter = RateLimiter.from_env()
            self.assertEqual(limiter.limit, 15)
            self.assertEqual(limiter.window_seconds, 30.0)


@patch.dict(os.environ, {"API_KEYS": "key-a,key-b", "API_AUTH_DISABLED": ""})
class RateLimiterApiIntegrationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.clock = FakeClock()
        self.store = JobStore(":memory:")
        self.limiter = RateLimiter(limit=2, window_seconds=60.0, clock=self.clock)
        self.app = create_app(
            search_client=FakeSearch(),
            job_store=self.store,
            rate_limiter=self.limiter,
            run_worker=False,
        )
        self.client = TestClient(self.app)

    def tearDown(self) -> None:
        self.store.close()

    def test_enforces_per_key_limits_across_protected_routes(self) -> None:
        r1 = self.client.post(
            "/v1/audit",
            json={"records": [{"name": "Andi"}]},
            headers={"X-API-Key": "key-a"},
        )
        self.assertEqual(r1.status_code, 200)
        self.assertEqual(r1.headers["X-RateLimit-Limit"], "2")
        self.assertEqual(r1.headers["X-RateLimit-Remaining"], "1")

        r2 = self.client.get("/v1/reviews", headers={"X-API-Key": "key-a"})
        self.assertEqual(r2.status_code, 200)
        self.assertEqual(r2.headers["X-RateLimit-Remaining"], "0")

        r3 = self.client.post(
            "/v1/audit",
            json={"records": [{"name": "Andi"}]},
            headers={"X-API-Key": "key-a"},
        )
        self.assertEqual(r3.status_code, 429)
        self.assertEqual(r3.headers["Retry-After"], "60")
        self.assertEqual(r3.headers["X-RateLimit-Remaining"], "0")

        # key-b is unaffected, and /healthz is never blocked.
        r_b = self.client.get("/v1/reviews", headers={"X-API-Key": "key-b"})
        self.assertEqual(r_b.status_code, 200)
        self.assertEqual(self.client.get("/healthz").status_code, 200)

        # Invalid API keys fail with 401 before rate limiting.
        bad = self.client.get("/v1/reviews", headers={"X-API-Key": "invalid"})
        self.assertEqual(bad.status_code, 401)

        # Window expires -> key-a can call again.
        self.clock.advance(60.0)
        r4 = self.client.get("/v1/reviews", headers={"X-API-Key": "key-a"})
        self.assertEqual(r4.status_code, 200)


if __name__ == "__main__":
    unittest.main()
