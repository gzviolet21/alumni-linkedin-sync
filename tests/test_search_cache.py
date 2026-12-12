import asyncio
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from alumni_sync.search.cache import SearchCache


class FakeClock:
    def __init__(self, initial: float = 1_000_000.0) -> None:
        self.now = initial

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


class SearchCacheTests(unittest.TestCase):
    def test_roundtrip_preserves_metadata_and_keys(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = Path(tmpdir) / "nested" / "cache.sqlite"
            cache = SearchCache(db_path=db_path, ttl_days=30)
            sample = [
                {
                    "link": "https://www.linkedin.com/in/budi/",
                    "title": "Budi | LinkedIn",
                    "snippet": "Jakarta",
                    "provider": "google_cse",
                    "pagemap": {"metatags": [{"og:title": "Budi"}]},
                    "rich_snippet": {"top": {"extensions": ["Jakarta"]}},
                }
            ]

            asyncio.run(cache.set("google_cse", "Budi", 5, sample))
            self.assertEqual(asyncio.run(cache.get("google_cse", "Budi", 5)), sample)
            self.assertIsNone(asyncio.run(cache.get("serpapi", "Budi", 5)))
            self.assertIsNone(asyncio.run(cache.get("google_cse", "Budi", 10)))
            self.assertIsNone(asyncio.run(cache.get("google_cse", "Other", 5)))

    def test_empty_result_list_cached_distinctly_from_miss(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            cache = SearchCache(db_path=Path(tmpdir) / "cache.sqlite", ttl_days=30)
            self.assertIsNone(asyncio.run(cache.get("serpapi", "missing", 5)))
            asyncio.run(cache.set("serpapi", "missing", 5, []))
            self.assertEqual(asyncio.run(cache.get("serpapi", "missing", 5)), [])

    def test_ttl_expiration_and_purge(self) -> None:
        clock = FakeClock()
        with tempfile.TemporaryDirectory() as tmpdir:
            cache = SearchCache(db_path=Path(tmpdir) / "cache.sqlite", ttl_days=2, clock=clock)
            asyncio.run(cache.set("brave", "q1", 5, [{"link": "u1", "title": "t", "snippet": "", "provider": "brave"}]))
            clock.advance(86400)  # +1 day
            asyncio.run(cache.set("brave", "q2", 5, [{"link": "u2", "title": "t", "snippet": "", "provider": "brave"}]))

            clock.advance(86400)  # now +2 days: q1 expired, q2 still valid
            self.assertIsNone(asyncio.run(cache.get("brave", "q1", 5)))
            self.assertIsNotNone(asyncio.run(cache.get("brave", "q2", 5)))

            clock.advance(86400)  # now +3 days: q2 expired too
            removed = asyncio.run(cache.purge_expired())
            self.assertEqual(removed, 1)

    def test_zero_ttl_disables_caching(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = Path(tmpdir) / "cache.sqlite"
            cache = SearchCache(db_path=db_path, ttl_days=0, negative_ttl_days=0)
            asyncio.run(cache.set("serpapi", "q", 5, [{"link": "u", "title": "t", "snippet": "", "provider": "serpapi"}]))
            asyncio.run(cache.set("serpapi", "empty", 5, []))
            self.assertIsNone(asyncio.run(cache.get("serpapi", "q", 5)))
            self.assertIsNone(asyncio.run(cache.get("serpapi", "empty", 5)))
            self.assertFalse(db_path.exists())

    def test_negative_ttl_expires_empty_results_earlier_than_hits(self) -> None:
        clock = FakeClock()
        with tempfile.TemporaryDirectory() as tmpdir:
            cache = SearchCache(
                db_path=Path(tmpdir) / "cache.sqlite",
                ttl_days=30,
                negative_ttl_days=3,
                clock=clock,
            )
            hit = [{"link": "https://linkedin.com/in/budi", "title": "Budi", "snippet": "", "provider": "serpapi"}]
            asyncio.run(cache.set("serpapi", "hit-query", 5, hit))
            asyncio.run(cache.set("serpapi", "miss-query", 5, []))

            clock.advance(3 * 86400)  # +3 days: negative cache expired, positive cache still valid
            self.assertIsNone(asyncio.run(cache.get("serpapi", "miss-query", 5)))
            self.assertEqual(asyncio.run(cache.get("serpapi", "hit-query", 5)), hit)

            clock.advance(27 * 86400)  # +30 days total: positive cache expired
            self.assertIsNone(asyncio.run(cache.get("serpapi", "hit-query", 5)))

    def test_zero_negative_ttl_skips_empty_only(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            cache = SearchCache(
                db_path=Path(tmpdir) / "cache.sqlite",
                ttl_days=30,
                negative_ttl_days=0,
            )
            hit = [{"link": "https://linkedin.com/in/budi", "title": "Budi", "snippet": "", "provider": "serpapi"}]
            asyncio.run(cache.set("serpapi", "hit", 5, hit))
            asyncio.run(cache.set("serpapi", "miss", 5, []))
            self.assertEqual(asyncio.run(cache.get("serpapi", "hit", 5)), hit)
            self.assertIsNone(asyncio.run(cache.get("serpapi", "miss", 5)))

    def test_from_env_reads_path_and_ttl(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            custom_path = str(Path(tmpdir) / "env.sqlite")
            with patch.dict(
                os.environ,
                {
                    "SEARCH_CACHE_PATH": custom_path,
                    "SEARCH_CACHE_TTL_DAYS": "7.5",
                    "SEARCH_CACHE_NEGATIVE_TTL_DAYS": "1.5",
                },
                clear=False,
            ):
                cache = SearchCache.from_env()
                self.assertEqual(cache.db_path, custom_path)
                self.assertEqual(cache.ttl_days, 7.5)
                self.assertEqual(cache.negative_ttl_days, 1.5)

    def test_concurrent_access_and_clear(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            cache = SearchCache(db_path=Path(tmpdir) / "concurrent.sqlite", ttl_days=30)

            async def worker(idx: int) -> list[dict] | None:
                item = [{"link": f"https://linkedin.com/in/{idx}", "title": str(idx), "snippet": "", "provider": "serpapi"}]
                await cache.set("serpapi", f"q-{idx}", 5, item)
                return await cache.get("serpapi", f"q-{idx}", 5)

            async def run_all() -> list[list[dict] | None]:
                return await asyncio.gather(*(worker(i) for i in range(20)))

            results = asyncio.run(run_all())
            self.assertEqual(len(results), 20)
            self.assertTrue(all(r is not None and len(r) == 1 for r in results))

            asyncio.run(cache.clear())
            self.assertIsNone(asyncio.run(cache.get("serpapi", "q-0", 5)))

    def test_in_memory_cache_and_close(self) -> None:
        cache = SearchCache(db_path=":memory:", ttl_days=1)
        try:
            asyncio.run(cache.set("serpapi", "q", 5, []))
            self.assertEqual(asyncio.run(cache.get("serpapi", "q", 5)), [])
        finally:
            cache.close()


if __name__ == "__main__":
    unittest.main()
