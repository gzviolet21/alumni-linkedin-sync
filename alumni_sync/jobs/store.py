"""SQLite-backed store for batch jobs, their per-record items, and the review queue.

One file, no server. The API process owns the database; the in-process worker
(`jobs/worker.py`) and the HTTP routes share one connection guarded by a lock.
Swap this class for a Redis/Postgres-backed one later without touching routes:
they only use the public methods below.
"""

from __future__ import annotations

import json
import os
import sqlite3
import threading
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

JOB_STATUSES = ("queued", "running", "completed", "failed")
ITEM_PENDING = "PENDING"
REVIEW_STATUSES = ("pending", "accepted", "rejected")

_SCHEMA = """
CREATE TABLE IF NOT EXISTS jobs (
    id TEXT PRIMARY KEY,
    owner TEXT NOT NULL,
    status TEXT NOT NULL,
    options_json TEXT NOT NULL,
    webhook_url TEXT NOT NULL DEFAULT '',
    total INTEGER NOT NULL,
    created_at TEXT NOT NULL,
    started_at TEXT,
    finished_at TEXT,
    error TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS jobs_status ON jobs(status, created_at);

CREATE TABLE IF NOT EXISTS job_items (
    job_id TEXT NOT NULL REFERENCES jobs(id) ON DELETE CASCADE,
    idx INTEGER NOT NULL,
    input_json TEXT NOT NULL,
    status TEXT NOT NULL,
    result_json TEXT NOT NULL DEFAULT '{}',
    updated_at TEXT NOT NULL,
    PRIMARY KEY (job_id, idx)
);

CREATE TABLE IF NOT EXISTS reviews (
    id TEXT PRIMARY KEY,
    owner TEXT NOT NULL,
    job_id TEXT NOT NULL REFERENCES jobs(id) ON DELETE CASCADE,
    item_idx INTEGER NOT NULL,
    status TEXT NOT NULL,
    threshold INTEGER NOT NULL,
    record_json TEXT NOT NULL,
    candidates_json TEXT NOT NULL,
    created_at TEXT NOT NULL,
    decided_at TEXT,
    UNIQUE (job_id, item_idx)
);
CREATE INDEX IF NOT EXISTS reviews_owner_status ON reviews(owner, status, created_at);

-- Append-only log of reviewer decisions with the scoring features at the time,
-- kept for tuning MATCH_THRESHOLD and the scoring weights later.
CREATE TABLE IF NOT EXISTS review_decisions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    review_id TEXT NOT NULL REFERENCES reviews(id) ON DELETE CASCADE,
    owner TEXT NOT NULL,
    decision TEXT NOT NULL,
    chosen_url TEXT NOT NULL DEFAULT '',
    chosen_score INTEGER,
    best_url TEXT NOT NULL DEFAULT '',
    best_score INTEGER,
    threshold INTEGER NOT NULL,
    reasons_json TEXT NOT NULL,
    note TEXT NOT NULL DEFAULT '',
    decided_at TEXT NOT NULL
);
"""


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


@dataclass
class Job:
    id: str
    owner: str
    status: str
    options: dict[str, Any]
    webhook_url: str
    total: int
    created_at: str
    started_at: str | None
    finished_at: str | None
    error: str
    counts: dict[str, int] = field(default_factory=dict)

    @property
    def processed(self) -> int:
        return self.total - self.counts.get(ITEM_PENDING, 0)


@dataclass
class JobItem:
    job_id: str
    index: int
    input: dict[str, Any]
    status: str
    result: dict[str, Any]


@dataclass
class Review:
    id: str
    owner: str
    job_id: str
    item_index: int
    status: str
    threshold: int
    record: dict[str, Any]
    candidates: list[dict[str, Any]]
    created_at: str
    decided_at: str | None
    decision: dict[str, Any] | None = None


class ReviewConflict(Exception):
    """The review was already decided."""


class JobStore:
    def __init__(self, path: str) -> None:
        if path != ":memory:":
            parent = os.path.dirname(os.path.abspath(path))
            os.makedirs(parent, exist_ok=True)
        self.path = path
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
        self._conn.row_factory = sqlite3.Row
        with self._lock:
            if path != ":memory:":
                self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.execute("PRAGMA foreign_keys=ON")
            self._conn.executescript(_SCHEMA)

    @classmethod
    def from_env(cls) -> JobStore:
        return cls(os.getenv("JOBS_DB_PATH", "").strip() or os.path.join("data", "jobs.sqlite3"))

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    # --- jobs ---------------------------------------------------------------

    def create_job(
        self,
        owner: str,
        records: list[dict[str, Any]],
        options: dict[str, Any],
        webhook_url: str = "",
    ) -> Job:
        job_id = uuid.uuid4().hex
        now = _now()
        with self._lock:
            self._conn.execute("BEGIN")
            try:
                self._conn.execute(
                    "INSERT INTO jobs (id, owner, status, options_json, webhook_url, total, created_at)"
                    " VALUES (?, ?, 'queued', ?, ?, ?, ?)",
                    (job_id, owner, json.dumps(options), webhook_url, len(records), now),
                )
                self._conn.executemany(
                    "INSERT INTO job_items (job_id, idx, input_json, status, updated_at) VALUES (?, ?, ?, ?, ?)",
                    [(job_id, i, json.dumps(r), ITEM_PENDING, now) for i, r in enumerate(records)],
                )
                self._conn.execute("COMMIT")
            except Exception:
                self._conn.execute("ROLLBACK")
                raise
        job = self.get_job(job_id)
        assert job is not None
        return job

    def _job_from_row(self, row: sqlite3.Row) -> Job:
        counts = {
            r["status"]: r["n"]
            for r in self._conn.execute(
                "SELECT status, COUNT(*) AS n FROM job_items WHERE job_id = ? GROUP BY status", (row["id"],)
            )
        }
        return Job(
            id=row["id"],
            owner=row["owner"],
            status=row["status"],
            options=json.loads(row["options_json"]),
            webhook_url=row["webhook_url"],
            total=row["total"],
            created_at=row["created_at"],
            started_at=row["started_at"],
            finished_at=row["finished_at"],
            error=row["error"],
            counts=counts,
        )

    def get_job(self, job_id: str, owner: str | None = None) -> Job | None:
        with self._lock:
            row = self._conn.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
            if row is None or (owner is not None and row["owner"] != owner):
                return None
            return self._job_from_row(row)

    def claim_next_job(self) -> Job | None:
        """Marks the oldest queued job as running and returns it."""
        with self._lock:
            row = self._conn.execute(
                "SELECT id FROM jobs WHERE status = 'queued' ORDER BY created_at, rowid LIMIT 1"
            ).fetchone()
            if row is None:
                return None
            self._conn.execute(
                "UPDATE jobs SET status = 'running', started_at = COALESCE(started_at, ?) WHERE id = ?",
                (_now(), row["id"]),
            )
            return self.get_job(row["id"])

    def requeue_interrupted(self) -> int:
        """Jobs left 'running' by a crash or restart go back to the queue; finished items are kept."""
        with self._lock:
            return self._conn.execute("UPDATE jobs SET status = 'queued' WHERE status = 'running'").rowcount

    def finish_job(self, job_id: str, *, error: str = "") -> None:
        with self._lock:
            self._conn.execute(
                "UPDATE jobs SET status = ?, finished_at = ?, error = ? WHERE id = ?",
                ("failed" if error else "completed", _now(), error, job_id),
            )

    # --- items --------------------------------------------------------------

    def _item_from_row(self, row: sqlite3.Row) -> JobItem:
        return JobItem(
            job_id=row["job_id"],
            index=row["idx"],
            input=json.loads(row["input_json"]),
            status=row["status"],
            result=json.loads(row["result_json"]),
        )

    def pending_items(self, job_id: str) -> list[JobItem]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM job_items WHERE job_id = ? AND status = ? ORDER BY idx", (job_id, ITEM_PENDING)
            ).fetchall()
            return [self._item_from_row(r) for r in rows]

    def list_items(self, job_id: str) -> list[JobItem]:
        with self._lock:
            rows = self._conn.execute("SELECT * FROM job_items WHERE job_id = ? ORDER BY idx", (job_id,)).fetchall()
            return [self._item_from_row(r) for r in rows]

    def get_item(self, job_id: str, idx: int) -> JobItem | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM job_items WHERE job_id = ? AND idx = ?", (job_id, idx)
            ).fetchone()
            return self._item_from_row(row) if row else None

    def save_item_result(
        self,
        job_id: str,
        idx: int,
        status: str,
        result: dict[str, Any],
        *,
        review: dict[str, Any] | None = None,
    ) -> str | None:
        """Stores one record's outcome. With `review`, also opens a review; returns its id."""
        now = _now()
        review_id = None
        with self._lock:
            self._conn.execute("BEGIN")
            try:
                if review is not None:
                    review_id = uuid.uuid4().hex
                    owner = self._conn.execute("SELECT owner FROM jobs WHERE id = ?", (job_id,)).fetchone()["owner"]
                    self._conn.execute(
                        "INSERT OR REPLACE INTO reviews (id, owner, job_id, item_idx, status, threshold,"
                        " record_json, candidates_json, created_at) VALUES (?, ?, ?, ?, 'pending', ?, ?, ?, ?)",
                        (
                            review_id,
                            owner,
                            job_id,
                            idx,
                            int(review["threshold"]),
                            json.dumps(review["record"]),
                            json.dumps(review["candidates"]),
                            now,
                        ),
                    )
                    result = {**result, "review_id": review_id}
                self._conn.execute(
                    "UPDATE job_items SET status = ?, result_json = ?, updated_at = ? WHERE job_id = ? AND idx = ?",
                    (status, json.dumps(result), now, job_id, idx),
                )
                self._conn.execute("COMMIT")
            except Exception:
                self._conn.execute("ROLLBACK")
                raise
        return review_id

    # --- reviews ------------------------------------------------------------

    def _review_from_row(self, row: sqlite3.Row) -> Review:
        decision = None
        if row["status"] != "pending":
            d = self._conn.execute(
                "SELECT decision, chosen_url, note, decided_at FROM review_decisions"
                " WHERE review_id = ? ORDER BY id DESC LIMIT 1",
                (row["id"],),
            ).fetchone()
            if d:
                decision = dict(d)
        return Review(
            id=row["id"],
            owner=row["owner"],
            job_id=row["job_id"],
            item_index=row["item_idx"],
            status=row["status"],
            threshold=row["threshold"],
            record=json.loads(row["record_json"]),
            candidates=json.loads(row["candidates_json"]),
            created_at=row["created_at"],
            decided_at=row["decided_at"],
            decision=decision,
        )

    def list_reviews(
        self,
        owner: str,
        *,
        status: str | None = "pending",
        job_id: str | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> tuple[list[Review], int]:
        where, params = ["owner = ?"], [owner]
        if status:
            where.append("status = ?")
            params.append(status)
        if job_id:
            where.append("job_id = ?")
            params.append(job_id)
        clause = " AND ".join(where)
        with self._lock:
            total = self._conn.execute(f"SELECT COUNT(*) FROM reviews WHERE {clause}", params).fetchone()[0]
            rows = self._conn.execute(
                f"SELECT * FROM reviews WHERE {clause} ORDER BY created_at, rowid LIMIT ? OFFSET ?",
                [*params, limit, offset],
            ).fetchall()
            return [self._review_from_row(r) for r in rows], total

    def get_review(self, review_id: str, owner: str | None = None) -> Review | None:
        with self._lock:
            row = self._conn.execute("SELECT * FROM reviews WHERE id = ?", (review_id,)).fetchone()
            if row is None or (owner is not None and row["owner"] != owner):
                return None
            return self._review_from_row(row)

    def decide_review(
        self,
        review_id: str,
        *,
        decision: str,
        chosen: dict[str, Any] | None,
        note: str,
        item_status: str,
        item_result: dict[str, Any],
    ) -> None:
        """Records the decision, logs its features for tuning, and updates the job item, atomically."""
        if decision not in ("accepted", "rejected"):
            raise ValueError(decision)
        now = _now()
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                row = self._conn.execute("SELECT * FROM reviews WHERE id = ?", (review_id,)).fetchone()
                if row is None:
                    raise KeyError(review_id)
                if row["status"] != "pending":
                    raise ReviewConflict(row["status"])
                candidates = json.loads(row["candidates_json"])
                best = candidates[0] if candidates else {}
                self._conn.execute(
                    "UPDATE reviews SET status = ?, decided_at = ? WHERE id = ?", (decision, now, review_id)
                )
                self._conn.execute(
                    "INSERT INTO review_decisions (review_id, owner, decision, chosen_url, chosen_score, best_url,"
                    " best_score, threshold, reasons_json, note, decided_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        review_id,
                        row["owner"],
                        decision,
                        (chosen or {}).get("url", ""),
                        (chosen or {}).get("score"),
                        best.get("url", ""),
                        best.get("score"),
                        row["threshold"],
                        json.dumps({c["url"]: c.get("reasons", []) for c in candidates}),
                        note,
                        now,
                    ),
                )
                self._conn.execute(
                    "UPDATE job_items SET status = ?, result_json = ?, updated_at = ? WHERE job_id = ? AND idx = ?",
                    (item_status, json.dumps(item_result), now, row["job_id"], row["item_idx"]),
                )
                self._conn.execute("COMMIT")
            except Exception:
                self._conn.execute("ROLLBACK")
                raise

    def decision_log(self, owner: str | None = None) -> list[dict[str, Any]]:
        """All stored decisions with their scoring features, for offline threshold/weight tuning."""
        with self._lock:
            sql = "SELECT * FROM review_decisions"
            rows = (
                self._conn.execute(sql + " WHERE owner = ? ORDER BY id", (owner,))
                if owner
                else self._conn.execute(sql + " ORDER BY id")
            ).fetchall()
            return [{**dict(r), "reasons": json.loads(r["reasons_json"])} for r in rows]
