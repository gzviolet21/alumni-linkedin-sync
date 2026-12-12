"""Signed async webhook delivery for finished batch jobs."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import logging
import time
from collections.abc import Callable
from typing import Any
from urllib.parse import urlsplit

import httpx

from .config import env_float, env_int, env_str
from .jobs.store import Job
from .search._http import SleepFn, compute_backoff, is_retryable_status, redact_url

logger = logging.getLogger(__name__)

DEFAULT_WEBHOOK_TIMEOUT_SECONDS = 10.0
DEFAULT_WEBHOOK_MAX_RETRIES = 3


def validate_webhook_url(url: str) -> str:
    """Validate an http(s) webhook URL; return '' when empty."""
    cleaned = (url or "").strip()
    if not cleaned:
        return ""
    parsed = urlsplit(cleaned)
    if parsed.scheme.lower() not in {"http", "https"} or not parsed.netloc:
        raise ValueError("Webhook URL must use http or https with a valid host.")
    return cleaned


def sign_webhook_payload(payload_bytes: bytes, secret: str, timestamp: int) -> str:
    """Return a replay-resistant HMAC-SHA256 signature header value."""
    signed_content = f"{timestamp}.".encode() + payload_bytes
    digest = hmac.new(secret.encode(), signed_content, hashlib.sha256).hexdigest()
    return f"t={timestamp},v1={digest}"


def verify_webhook_signature(
    payload_bytes: bytes,
    signature_header: str,
    secret: str,
    *,
    tolerance_seconds: int = 300,
    now: int | None = None,
) -> bool:
    """Verify an X-Webhook-Signature header created by sign_webhook_payload."""
    if not secret or not signature_header:
        return False
    parts: dict[str, str] = {}
    for item in signature_header.split(","):
        key, sep, value = item.strip().partition("=")
        if sep:
            parts[key] = value
    ts_raw = parts.get("t", "")
    provided = parts.get("v1", "")
    if not ts_raw or not provided:
        return False
    try:
        timestamp = int(ts_raw)
    except ValueError:
        return False

    current = int(time.time()) if now is None else now
    if tolerance_seconds >= 0 and abs(current - timestamp) > tolerance_seconds:
        return False

    expected_header = sign_webhook_payload(payload_bytes, secret, timestamp)
    expected_digest = expected_header.split("v1=", 1)[1]
    return hmac.compare_digest(expected_digest, provided)


def build_webhook_payload(job: Job) -> dict[str, Any]:
    """Build the JSON payload delivered when a job finishes."""
    event = "job.failed" if job.status == "failed" else "job.completed"
    return {
        "event": event,
        "job": {
            "id": job.id,
            "status": job.status,
            "total": job.total,
            "processed": job.processed,
            "counts": dict(job.counts),
            "created_at": job.created_at,
            "started_at": job.started_at,
            "finished_at": job.finished_at,
            "error": job.error,
            "results_url": f"/v1/jobs/{job.id}/results.csv",
        },
    }


class WebhookDeliverer:
    """JobHook callable that POSTs a signed job summary with retries."""

    def __init__(
        self,
        *,
        secret: str | None = None,
        timeout: float | None = None,
        max_retries: int | None = None,
        base_delay: float = 1.0,
        client: httpx.AsyncClient | None = None,
        sleep: SleepFn = asyncio.sleep,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self._secret = secret
        self.timeout = (
            float(timeout)
            if timeout is not None
            else env_float("WEBHOOK_TIMEOUT_SECONDS", DEFAULT_WEBHOOK_TIMEOUT_SECONDS)
        )
        self.max_retries = (
            int(max_retries)
            if max_retries is not None
            else env_int("WEBHOOK_MAX_RETRIES", DEFAULT_WEBHOOK_MAX_RETRIES)
        )
        self.base_delay = base_delay
        self._client = client
        self._sleep = sleep
        self._clock = clock

    def _resolve_secret(self) -> str:
        if self._secret is not None:
            return self._secret.strip()
        return env_str("WEBHOOK_SECRET", "")

    async def deliver(self, job: Job) -> bool:
        """Deliver the job webhook if webhook_url is set. Return True if delivered."""
        url = validate_webhook_url(job.webhook_url)
        if not url:
            return False

        payload = build_webhook_payload(job)
        body_bytes = json.dumps(payload, separators=(",", ":"), sort_keys=True).encode()
        timestamp = int(self._clock())
        headers = {
            "Content-Type": "application/json",
            "X-Webhook-Event": payload["event"],
            "X-Webhook-Id": job.id,
            "X-Webhook-Timestamp": str(timestamp),
        }
        secret = self._resolve_secret()
        if secret:
            headers["X-Webhook-Signature"] = sign_webhook_payload(
                body_bytes, secret, timestamp
            )

        async def _post_with_retries(active_client: httpx.AsyncClient) -> None:
            attempt = 0
            while True:
                try:
                    response = await active_client.post(url, content=body_bytes, headers=headers)
                except httpx.TransportError as exc:
                    if attempt >= self.max_retries:
                        logger.warning(
                            "Webhook delivery for job %s failed (%s)",
                            job.id,
                            type(exc).__name__,
                        )
                        raise
                    await self._sleep(compute_backoff(attempt, base_delay=self.base_delay))
                    attempt += 1
                    continue

                if is_retryable_status(response.status_code):
                    if attempt < self.max_retries:
                        await self._sleep(compute_backoff(attempt, base_delay=self.base_delay))
                        attempt += 1
                        continue
                    logger.warning(
                        "Webhook delivery for job %s exhausted retries (status=%s, url=%s)",
                        job.id,
                        response.status_code,
                        redact_url(response.request.url),
                    )
                    response.raise_for_status()

                response.raise_for_status()
                return

        if self._client is not None:
            await _post_with_retries(self._client)
        else:
            async with httpx.AsyncClient(timeout=self.timeout) as owned_client:
                await _post_with_retries(owned_client)
        return True

    async def __call__(self, job: Job) -> None:
        """JobWorker hook entry point."""
        await self.deliver(job)


def build_webhook_hook(
    *,
    secret: str | None = None,
    timeout: float | None = None,
    max_retries: int | None = None,
    client: httpx.AsyncClient | None = None,
) -> WebhookDeliverer:
    """Create a WebhookDeliverer configured from environment variables."""
    return WebhookDeliverer(
        secret=secret,
        timeout=timeout,
        max_retries=max_retries,
        client=client,
    )


async def deliver_job_webhook(job: Job) -> None:
    """Default JobHook function that delivers webhooks using env settings."""
    await build_webhook_hook().deliver(job)
