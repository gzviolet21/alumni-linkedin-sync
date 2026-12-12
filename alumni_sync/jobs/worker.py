"""In-process background worker: runs queued jobs inside the API's event loop.

One job at a time, with up to JOB_CONCURRENCY records of that job in flight. Results are
written per record, so a restart resumes where it stopped (`requeue_interrupted`).

Plug-in point: `hooks` are awaited with the finished `Job` (completed or failed). The
webhook module registers itself here; a hook that raises is logged and never fails the job.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from typing import Any

from ..core.matching import DEFAULT_THRESHOLD
from ..core.models import InstitutionProfile
from .pipeline import process_record
from .store import Job, JobStore

log = logging.getLogger(__name__)

JobHook = Callable[[Job], Awaitable[None]]


class JobWorker:
    def __init__(
        self,
        store: JobStore,
        get_search_client: Callable[[], Any],
        default_institution: InstitutionProfile,
        *,
        concurrency: int = 2,
        hooks: list[JobHook] | None = None,
        idle_poll_seconds: float = 2.0,
    ) -> None:
        self.store = store
        self.get_search_client = get_search_client
        self.default_institution = default_institution
        self.concurrency = max(1, concurrency)
        self.hooks: list[JobHook] = list(hooks or [])
        self.idle_poll_seconds = idle_poll_seconds
        self._wake = asyncio.Event()
        self._task: asyncio.Task[None] | None = None
        self._stopping = False

    def start(self) -> None:
        self.store.requeue_interrupted()
        self._stopping = False
        self._task = asyncio.create_task(self._run(), name="job-worker")

    def notify(self) -> None:
        """Wake the worker right away after a job is queued."""
        self._wake.set()

    async def stop(self) -> None:
        self._stopping = True
        self._wake.set()
        if self._task is not None:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            self._task = None

    async def _run(self) -> None:
        while not self._stopping:
            job = self.store.claim_next_job()
            if job is None:
                self._wake.clear()
                try:
                    await asyncio.wait_for(self._wake.wait(), timeout=self.idle_poll_seconds)
                except asyncio.TimeoutError:
                    pass
                continue
            await self.run_job(job)

    async def run_job(self, job: Job) -> None:
        error = ""
        try:
            await self._process(job)
        except asyncio.CancelledError:
            # Shutdown mid-job: leave it 'running' so the next start requeues it.
            raise
        except Exception as exc:
            log.exception("Job %s failed", job.id)
            error = f"{type(exc).__name__}: {exc}"[:500]
        self.store.finish_job(job.id, error=error)
        finished = self.store.get_job(job.id)
        if finished is not None:
            await self._run_hooks(finished)

    async def _process(self, job: Job) -> None:
        opts = job.options
        institution = (
            InstitutionProfile(**opts["institution"]) if opts.get("institution") else self.default_institution
        )
        threshold = int(opts.get("threshold", DEFAULT_THRESHOLD))
        refresh = bool(opts.get("refresh", False))
        client = self.get_search_client()
        queue: asyncio.Queue[Any] = asyncio.Queue()
        for item in self.store.pending_items(job.id):
            queue.put_nowait(item)

        async def lane() -> None:
            while True:
                try:
                    item = queue.get_nowait()
                except asyncio.QueueEmpty:
                    return
                outcome = await process_record(
                    item.input,
                    item.index,
                    search=client.search,
                    institution=institution,
                    threshold=threshold,
                    refresh=refresh,
                )
                self.store.save_item_result(job.id, item.index, outcome.status, outcome.result, review=outcome.review)

        lanes = [asyncio.create_task(lane()) for _ in range(min(self.concurrency, queue.qsize()) or 1)]
        try:
            await asyncio.gather(*lanes)
        finally:
            for t in lanes:
                t.cancel()

    async def _run_hooks(self, job: Job) -> None:
        for hook in self.hooks:
            try:
                await hook(job)
            except Exception:
                log.exception("Job hook %r failed for job %s", hook, job.id)
