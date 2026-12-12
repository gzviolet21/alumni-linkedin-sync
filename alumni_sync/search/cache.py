"""Async-safe SQLite TTL cache for search provider responses."""

from __future__ import annotations

import asyncio
import json
import sqlite3
import threading
import time
from collections.abc import Callable
from contextlib import closing
from pathlib import Path

from ..config import env_float, env_str
from .base import SearchResult

DEFAULT_CACHE_PATH = ".cache/search.sqlite"
DEFAULT_TTL_DAYS = 30.0
DEFAULT_NEGATIVE_TTL_DAYS = 3.0
SECONDS_PER_DAY = 86400.0

_CREATE_TABLE_SQL = """
CREATE TABLE IF NOT EXISTS search_cache (
    provider TEXT NOT NULL,
    query TEXT NOT NULL,
    num INTEGER NOT NULL,
    results_json TEXT NOT NULL,
    created_at REAL NOT NULL,
    expires_at REAL NOT NULL,
    PRIMARY KEY (provider, query, num)
)
"""


class SearchCache:
    """SQLite-backed TTL cache keyed by (provider, query, num)."""

    def __init__(
        self,
        db_path: str | Path | None = None,
        ttl_days: float | None = None,
        negative_ttl_days: float | None = None,
        *,
        clock: Callable[[], float] = time.time,
    ) -> None:
        resolved_path = (
            str(db_path)
            if db_path is not None
            else env_str("SEARCH_CACHE_PATH", DEFAULT_CACHE_PATH)
        )
        resolved_ttl = (
            float(ttl_days)
            if ttl_days is not None
            else env_float("SEARCH_CACHE_TTL_DAYS", DEFAULT_TTL_DAYS)
        )
        resolved_negative_ttl = (
            float(negative_ttl_days)
            if negative_ttl_days is not None
            else env_float("SEARCH_CACHE_NEGATIVE_TTL_DAYS", DEFAULT_NEGATIVE_TTL_DAYS)
        )
        self.db_path = resolved_path
        self.ttl_days = max(0.0, resolved_ttl)
        self.negative_ttl_days = max(0.0, resolved_negative_ttl)
        self._ttl_seconds = self.ttl_days * SECONDS_PER_DAY
        self._negative_ttl_seconds = self.negative_ttl_days * SECONDS_PER_DAY
        self._clock = clock
        self._lock = threading.Lock()
        self._memory_conn: sqlite3.Connection | None = None
        self._initialized = False

    @classmethod
    def from_env(cls) -> SearchCache:
        """Build a SearchCache configured from environment variables."""
        return cls(
            db_path=env_str("SEARCH_CACHE_PATH", DEFAULT_CACHE_PATH),
            ttl_days=env_float("SEARCH_CACHE_TTL_DAYS", DEFAULT_TTL_DAYS),
            negative_ttl_days=env_float(
                "SEARCH_CACHE_NEGATIVE_TTL_DAYS", DEFAULT_NEGATIVE_TTL_DAYS
            ),
        )

    def _is_memory(self) -> bool:
        return self.db_path == ":memory:"

    def _run_db(self, fn: Callable[[sqlite3.Connection], object]) -> object:
        with self._lock:
            if self._is_memory():
                if self._memory_conn is None:
                    self._memory_conn = sqlite3.connect(":memory:", check_same_thread=False)
                conn = self._memory_conn
                if not self._initialized:
                    conn.execute(_CREATE_TABLE_SQL)
                    conn.commit()
                    self._initialized = True
                return fn(conn)

            path = Path(self.db_path)
            path.parent.mkdir(parents=True, exist_ok=True)
            with closing(sqlite3.connect(path, timeout=10.0)) as conn:
                conn.execute("PRAGMA journal_mode=WAL")
                conn.execute("PRAGMA busy_timeout=5000")
                if not self._initialized:
                    conn.execute(_CREATE_TABLE_SQL)
                    conn.commit()
                    self._initialized = True
                return fn(conn)

    def _get_sync(self, provider: str, query: str, num: int) -> list[SearchResult] | None:
        if self._ttl_seconds <= 0 and self._negative_ttl_seconds <= 0:
            return None
        if not self._is_memory() and not Path(self.db_path).exists():
            return None
        now = self._clock()

        def _op(conn: sqlite3.Connection) -> list[SearchResult] | None:
            row = conn.execute(
                "SELECT results_json, expires_at FROM search_cache "
                "WHERE provider = ? AND query = ? AND num = ?",
                (provider, query, num),
            ).fetchone()
            if row is None:
                return None
            results_json, expires_at = row
            if now >= expires_at:
                conn.execute(
                    "DELETE FROM search_cache WHERE provider = ? AND query = ? AND num = ?",
                    (provider, query, num),
                )
                conn.commit()
                return None
            loaded = json.loads(results_json)
            return loaded if isinstance(loaded, list) else None

        return self._run_db(_op)  # type: ignore[return-value]

    def _set_sync(
        self, provider: str, query: str, num: int, results: list[SearchResult]
    ) -> None:
        ttl_seconds = self._ttl_seconds if results else self._negative_ttl_seconds
        if ttl_seconds <= 0:
            return
        now = self._clock()
        expires_at = now + ttl_seconds
        payload = json.dumps(results)

        def _op(conn: sqlite3.Connection) -> None:
            conn.execute(
                "INSERT OR REPLACE INTO search_cache "
                "(provider, query, num, results_json, created_at, expires_at) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (provider, query, num, payload, now, expires_at),
            )
            conn.commit()

        self._run_db(_op)

    def _purge_expired_sync(self) -> int:
        if not self._is_memory() and not Path(self.db_path).exists():
            return 0
        now = self._clock()

        def _op(conn: sqlite3.Connection) -> int:
            cursor = conn.execute(
                "DELETE FROM search_cache WHERE expires_at <= ?",
                (now,),
            )
            conn.commit()
            return int(cursor.rowcount)

        return self._run_db(_op)  # type: ignore[return-value]

    def _clear_sync(self) -> None:
        if not self._is_memory() and not Path(self.db_path).exists():
            return

        def _op(conn: sqlite3.Connection) -> None:
            conn.execute("DELETE FROM search_cache")
            conn.commit()

        self._run_db(_op)

    async def get(self, provider: str, query: str, num: int) -> list[SearchResult] | None:
        """Return cached results if present and unexpired, else None."""
        return await asyncio.to_thread(self._get_sync, provider, query, num)

    async def set(
        self, provider: str, query: str, num: int, results: list[SearchResult]
    ) -> None:
        """Store results in the cache under (provider, query, num)."""
        await asyncio.to_thread(self._set_sync, provider, query, num, results)

    async def purge_expired(self) -> int:
        """Delete expired rows and return the number removed."""
        return await asyncio.to_thread(self._purge_expired_sync)

    async def clear(self) -> None:
        """Remove all cached entries."""
        await asyncio.to_thread(self._clear_sync)

    def close(self) -> None:
        """Close the persistent in-memory connection if one was opened."""
        with self._lock:
            if self._memory_conn is not None:
                self._memory_conn.close()
                self._memory_conn = None
                self._initialized = False
