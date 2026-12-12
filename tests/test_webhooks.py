import asyncio
import json
import os
import time
import unittest
from unittest.mock import patch

import httpx
from fastapi.testclient import TestClient

from alumni_sync.api.app import create_app
from alumni_sync.jobs.store import Job, JobStore
from alumni_sync.webhooks import (
    WebhookDeliverer,
    verify_webhook_signature,
)


async def _no_sleep(_seconds: float) -> None:
    return None


def _sample_job(
    *,
    job_id: str = "job-123",
    status: str = "completed",
    webhook_url: str = "https://receiver.example.com/hooks/alumni",
    error: str = "",
) -> Job:
    return Job(
        id=job_id,
        owner="owner1",
        status=status,
        options={},
        webhook_url=webhook_url,
        total=2,
        created_at="2026-12-12T08:00:00+00:00",
        started_at="2026-12-12T08:00:01+00:00",
        finished_at="2026-12-12T08:00:05+00:00",
        error=error,
        counts={"ENRICHED": 2} if status == "completed" else {"ERROR": 2},
    )


class FakeSearch:
    async def search(self, query: str, *, num: int = 5) -> list[dict]:
        return [
            {
                "link": "https://www.linkedin.com/in/budi-santoso/",
                "title": "Budi Santoso - Engineer - Pertamina | LinkedIn",
                "snippet": "Jakarta · Universitas Indonesia Teknik Kimia",
            }
        ]

    def configured_providers(self) -> list[str]:
        return ["fake"]


class WebhookDelivererTests(unittest.TestCase):
    def test_empty_url_is_noop_and_invalid_scheme_raises(self) -> None:
        calls = 0

        def handler(_request: httpx.Request) -> httpx.Response:
            nonlocal calls
            calls += 1
            return httpx.Response(200)

        async def run() -> None:
            async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
                deliverer = WebhookDeliverer(client=client, base_delay=0, sleep=_no_sleep)
                self.assertFalse(await deliverer.deliver(_sample_job(webhook_url="")))
                with self.assertRaises(ValueError):
                    await deliverer.deliver(_sample_job(webhook_url="ftp://example.com/hook"))

        asyncio.run(run())
        self.assertEqual(calls, 0)

    def test_delivers_signed_post_for_completed_and_failed_jobs(self) -> None:
        captured: list[httpx.Request] = []
        secret = "whsec_test_123"
        fixed_now = 1_700_000_123.0

        def handler(request: httpx.Request) -> httpx.Response:
            captured.append(request)
            return httpx.Response(200, json={"ok": True})

        async def run() -> None:
            async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
                deliverer = WebhookDeliverer(
                    secret=secret,
                    client=client,
                    base_delay=0,
                    sleep=_no_sleep,
                    clock=lambda: fixed_now,
                )
                self.assertTrue(await deliverer.deliver(_sample_job(status="completed")))
                self.assertTrue(
                    await deliverer.deliver(_sample_job(status="failed", error="boom"))
                )

        asyncio.run(run())
        self.assertEqual(len(captured), 2)

        req1 = captured[0]
        self.assertEqual(req1.method, "POST")
        self.assertEqual(req1.headers["X-Webhook-Event"], "job.completed")
        self.assertEqual(req1.headers["X-Webhook-Id"], "job-123")
        self.assertEqual(req1.headers["X-Webhook-Timestamp"], "1700000123")
        sig = req1.headers["X-Webhook-Signature"]
        self.assertTrue(
            verify_webhook_signature(req1.content, sig, secret, now=int(fixed_now))
        )
        self.assertFalse(
            verify_webhook_signature(b"{}", sig, secret, now=int(fixed_now))
        )
        self.assertFalse(
            verify_webhook_signature(req1.content, sig, "wrong-secret", now=int(fixed_now))
        )
        self.assertFalse(
            verify_webhook_signature(
                req1.content, sig, secret, tolerance_seconds=60, now=int(fixed_now) + 120
            )
        )

        body1 = json.loads(req1.content.decode())
        self.assertEqual(body1["event"], "job.completed")
        self.assertEqual(body1["job"]["results_url"], "/v1/jobs/job-123/results.csv")

        req2 = captured[1]
        self.assertEqual(req2.headers["X-Webhook-Event"], "job.failed")
        self.assertEqual(json.loads(req2.content.decode())["job"]["error"], "boom")

    def test_unset_secret_omits_signature_header(self) -> None:
        captured: list[httpx.Request] = []

        def handler(request: httpx.Request) -> httpx.Response:
            captured.append(request)
            return httpx.Response(204)

        async def run() -> None:
            async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
                with patch.dict(os.environ, {"WEBHOOK_SECRET": ""}, clear=False):
                    deliverer = WebhookDeliverer(client=client, base_delay=0, sleep=_no_sleep)
                    await deliverer.deliver(_sample_job())

        asyncio.run(run())
        self.assertNotIn("X-Webhook-Signature", captured[0].headers)

    def test_retries_429_5xx_and_transport_error_with_backoff(self) -> None:
        delays: list[float] = []
        attempt = 0

        async def record_sleep(seconds: float) -> None:
            delays.append(seconds)

        def handler(request: httpx.Request) -> httpx.Response:
            nonlocal attempt
            attempt += 1
            if attempt == 1:
                raise httpx.ConnectError("connection reset", request=request)
            if attempt == 2:
                return httpx.Response(429)
            if attempt == 3:
                return httpx.Response(503)
            return httpx.Response(200)

        async def run() -> bool:
            async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
                deliverer = WebhookDeliverer(
                    client=client,
                    max_retries=3,
                    base_delay=0.5,
                    sleep=record_sleep,
                )
                return await deliverer.deliver(_sample_job())

        self.assertTrue(asyncio.run(run()))
        self.assertEqual(attempt, 4)
        self.assertEqual(len(delays), 3)
        self.assertGreater(delays[1], delays[0])
        self.assertGreater(delays[2], delays[1])

    def test_non_retryable_404_does_not_retry(self) -> None:
        attempts = 0

        def handler(_request: httpx.Request) -> httpx.Response:
            nonlocal attempts
            attempts += 1
            return httpx.Response(404)

        async def run() -> None:
            async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
                deliverer = WebhookDeliverer(
                    client=client,
                    max_retries=3,
                    base_delay=0,
                    sleep=_no_sleep,
                )
                await deliverer.deliver(_sample_job())

        with self.assertRaises(httpx.HTTPStatusError):
            asyncio.run(run())
        self.assertEqual(attempts, 1)


@patch.dict(os.environ, {"API_KEYS": "test-key", "API_AUTH_DISABLED": ""})
class WebhookAppIntegrationTests(unittest.TestCase):
    def test_create_app_job_hooks_delivers_signed_webhook_on_completion(self) -> None:
        received: list[httpx.Request] = []
        secret = "integration-secret"

        def handler(request: httpx.Request) -> httpx.Response:
            received.append(request)
            return httpx.Response(200)

        store = JobStore(":memory:")
        http_client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        deliverer = WebhookDeliverer(
            secret=secret,
            client=http_client,
            base_delay=0,
            sleep=_no_sleep,
        )
        app = create_app(search_client=FakeSearch(), job_store=store, job_hooks=[deliverer])
        try:
            with TestClient(app) as client:
                resp = client.post(
                    "/v1/jobs",
                    json={
                        "records": [{"name": "Budi Santoso", "program": "TK"}],
                        "webhook_url": "https://hooks.example.com/done",
                    },
                    headers={"X-API-Key": "test-key"},
                )
                self.assertEqual(resp.status_code, 202, resp.text)
                job_id = resp.json()["id"]

                deadline = time.monotonic() + 5.0
                while time.monotonic() < deadline and not received:
                    time.sleep(0.02)

                job_state = client.get(
                    f"/v1/jobs/{job_id}", headers={"X-API-Key": "test-key"}
                ).json()
                self.assertEqual(job_state["status"], "completed")
                self.assertEqual(len(received), 1)
                self.assertTrue(
                    verify_webhook_signature(
                        received[0].content,
                        received[0].headers["X-Webhook-Signature"],
                        secret,
                    )
                )
        finally:
            asyncio.run(http_client.aclose())
            store.close()

    def test_failing_webhook_does_not_fail_job(self) -> None:
        def handler(_request: httpx.Request) -> httpx.Response:
            return httpx.Response(500)

        store = JobStore(":memory:")
        http_client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        deliverer = WebhookDeliverer(
            client=http_client,
            max_retries=1,
            base_delay=0,
            sleep=_no_sleep,
        )
        app = create_app(search_client=FakeSearch(), job_store=store, job_hooks=[deliverer])
        try:
            with TestClient(app) as client:
                resp = client.post(
                    "/v1/jobs",
                    json={
                        "records": [{"name": "Budi Santoso"}],
                        "webhook_url": "https://hooks.example.com/fail",
                    },
                    headers={"X-API-Key": "test-key"},
                )
                job_id = resp.json()["id"]
                deadline = time.monotonic() + 5.0
                status_val = "queued"
                while time.monotonic() < deadline:
                    status_val = client.get(
                        f"/v1/jobs/{job_id}", headers={"X-API-Key": "test-key"}
                    ).json()["status"]
                    if status_val in ("completed", "failed"):
                        break
                    time.sleep(0.02)
                self.assertEqual(status_val, "completed")
        finally:
            asyncio.run(http_client.aclose())
            store.close()


if __name__ == "__main__":
    unittest.main()
