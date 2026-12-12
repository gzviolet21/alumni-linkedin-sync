import asyncio
import os
import tempfile
import time
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient

from alumni_sync.api.app import create_app
from alumni_sync.jobs.store import JobStore

KEY = {"X-API-Key": "test-key"}
OTHER = {"X-API-Key": "other"}

BUDI = {
    "link": "https://id.linkedin.com/in/budi-santoso-12345?trk=x",
    "title": "Budi Santoso - Process Engineer - PT Pertamina (Persero) | LinkedIn",
    "snippet": "Lokasi: Jakarta · Universitas Indonesia Teknik Kimia",
}
# Weak result: only a first-name hit, scores under the default threshold.
WEAK = {
    "link": "https://www.linkedin.com/in/rani-x/",
    "title": "Rani - Analyst - Bank ABC | LinkedIn",
    "snippet": "Lokasi: Bandung",
}


class RoutingSearch:
    """Returns results by substring of the query; records every query."""

    def __init__(self, routes=None, providers=("fake",), fail_on=None):
        self.routes = routes or {}
        self.providers = list(providers)
        self.fail_on = fail_on
        self.queries: list[str] = []

    async def search(self, query, *, num=5):
        self.queries.append(query)
        if self.fail_on and self.fail_on in query:
            raise RuntimeError("provider down")
        for needle, results in self.routes.items():
            if needle in query:
                return results
        return []

    def configured_providers(self):
        return self.providers


def wait_done(c: TestClient, job_id: str, headers=KEY, timeout=5.0) -> dict:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        job = c.get(f"/v1/jobs/{job_id}", headers=headers).json()
        if job["status"] in ("completed", "failed"):
            return job
        time.sleep(0.02)
    raise AssertionError(f"job {job_id} did not finish: {job}")


def results_rows(c: TestClient, job_id: str, headers=KEY) -> list[dict]:
    import csv
    import io

    r = c.get(f"/v1/jobs/{job_id}/results.csv", headers=headers)
    assert r.status_code == 200, r.text
    assert r.headers["content-type"].startswith("text/csv")
    return list(csv.DictReader(io.StringIO(r.text)))


@patch.dict(os.environ, {"API_KEYS": "test-key,other", "API_AUTH_DISABLED": ""})
class JobsApiTests(unittest.TestCase):
    def setUp(self):
        self.store = JobStore(":memory:")
        self.search = RoutingSearch(routes={"Budi Santoso": [BUDI], "budi-santoso-12345": [BUDI], "Rani": [WEAK]})
        self.hooked = []

        async def hook(job):
            self.hooked.append((job.id, job.status))

        self.app = create_app(search_client=self.search, job_store=self.store, job_hooks=[hook])

    def tearDown(self):
        self.store.close()

    def test_json_job_runs_each_pipeline_branch(self):
        records = [
            # complete: no search spend
            {
                "name": "Andi Wijaya",
                "linkedin_url": "https://www.linkedin.com/in/andi-wijaya/",
                "company": "Unilever",
                "role": "Engineer",
                "ref": "row-5",
            },
            {"name": "Budi Santoso", "program": "TK"},  # matched by search, then enriched
            {"name": "Budi Santoso", "linkedin_url": "linkedin.com/in/budi-santoso-12345"},  # enrich only
            {"name": "Siti Aminah", "linkedin_url": "https://www.linkedin.com/in/johndoe"},  # URL mismatch
            {"name": "Rani Ayu"},  # weak match -> review queue
            {"name": "Nobody Atall"},  # no candidate
        ]
        with TestClient(self.app) as c:
            r = c.post("/v1/jobs", json={"records": records}, headers=KEY)
            self.assertEqual(r.status_code, 202, r.text)
            job = wait_done(c, r.json()["id"])
            rows = results_rows(c, job["id"])

        self.assertEqual(job["status"], "completed")
        self.assertEqual(job["processed"], 6)
        statuses = [row["item_status"] for row in rows]
        self.assertEqual(
            statuses, ["COMPLETE", "ENRICHED", "ENRICHED", "URL_MISMATCH", "NEEDS_REVIEW", "NO_CANDIDATE"]
        )
        self.assertEqual(rows[0]["ref"], "row-5")
        self.assertEqual(rows[1]["linkedin_url"], "https://www.linkedin.com/in/budi-santoso-12345/")
        self.assertEqual(rows[1]["url_source"], "matched")
        self.assertEqual(rows[1]["company"], "PT Pertamina (Persero)")
        self.assertEqual(rows[2]["role"], "Process Engineer")
        self.assertTrue(rows[4]["review_id"])
        self.assertFalse(any("Andi Wijaya" in q or "johndoe" in q for q in self.search.queries))
        self.assertEqual(self.hooked, [(job["id"], "completed")])

    def test_csv_upload_multipart_and_raw(self):
        csv_text = "Nama,NPM,Prodi,LinkedIn\nBudi Santoso,123,TK,\n,,,\n"
        with TestClient(self.app) as c:
            r = c.post(
                "/v1/jobs",
                files={"file": ("alumni.csv", csv_text, "text/csv")},
                data={"threshold": "60", "refresh": "true"},
                headers=KEY,
            )
            self.assertEqual(r.status_code, 202, r.text)
            self.assertEqual(r.json()["total"], 1)
            self.assertEqual(r.json()["options"]["threshold"], 60)
            self.assertTrue(r.json()["options"]["refresh"])
            rows = results_rows(c, wait_done(c, r.json()["id"])["id"])
            self.assertEqual(rows[0]["student_id"], "123")
            self.assertEqual(rows[0]["item_status"], "ENRICHED")

            r2 = c.post("/v1/jobs", content=csv_text, headers={**KEY, "Content-Type": "text/csv"})
            self.assertEqual(r2.status_code, 202, r2.text)

    def test_csv_validation(self):
        c = TestClient(self.app)
        bad = c.post("/v1/jobs", files={"file": ("a.csv", "foo,bar\n1,2\n", "text/csv")}, headers=KEY)
        self.assertEqual(bad.status_code, 422)
        self.assertIn("name", bad.json()["detail"])
        empty = c.post("/v1/jobs", files={"file": ("a.csv", "name\n", "text/csv")}, headers=KEY)
        self.assertEqual(empty.status_code, 422)
        self.assertEqual(c.post("/v1/jobs", json={"records": []}, headers=KEY).status_code, 422)
        self.assertEqual(
            c.post("/v1/jobs", content=b"x", headers={**KEY, "Content-Type": "application/xml"}).status_code, 415
        )

    def test_auth_owner_scoping_and_404(self):
        c = TestClient(self.app)
        self.assertEqual(c.post("/v1/jobs", json={"records": [{"name": "A"}]}).status_code, 401)
        job_id = c.post("/v1/jobs", json={"records": [{"name": "A"}]}, headers=KEY).json()["id"]
        self.assertEqual(c.get(f"/v1/jobs/{job_id}", headers=KEY).status_code, 200)
        self.assertEqual(c.get(f"/v1/jobs/{job_id}", headers=OTHER).status_code, 404)
        self.assertEqual(c.get(f"/v1/jobs/{job_id}/results.csv", headers=OTHER).status_code, 404)
        self.assertEqual(c.get("/v1/jobs/nope", headers=KEY).status_code, 404)

    def test_no_provider_is_503(self):
        app = create_app(search_client=RoutingSearch(providers=()), job_store=self.store, run_worker=False)
        r = TestClient(app).post("/v1/jobs", json={"records": [{"name": "A"}]}, headers=KEY)
        self.assertEqual(r.status_code, 503)

    def test_provider_error_marks_record_not_job(self):
        search = RoutingSearch(routes={"Budi Santoso": [BUDI]}, fail_on="Rani")
        app = create_app(search_client=search, job_store=self.store)
        with TestClient(app) as c:
            job_id = c.post(
                "/v1/jobs", json={"records": [{"name": "Rani Ayu"}, {"name": "Budi Santoso"}]}, headers=KEY
            ).json()["id"]
            job = wait_done(c, job_id)
            rows = results_rows(c, job_id)
        self.assertEqual(job["status"], "completed")
        self.assertEqual([r["item_status"] for r in rows], ["ERROR", "ENRICHED"])
        self.assertIn("Search provider error", rows[0]["notes"])

    def test_pending_rows_before_worker_runs(self):
        app = create_app(search_client=self.search, job_store=self.store, run_worker=False)
        c = TestClient(app)
        job = c.post("/v1/jobs", json={"records": [{"name": "A"}, {"name": "B"}]}, headers=KEY).json()
        self.assertEqual(job["status"], "queued")
        self.assertEqual(job["counts"], {"PENDING": 2})
        self.assertEqual([r["item_status"] for r in results_rows(c, job["id"])], ["PENDING", "PENDING"])

    def test_rate_limiter_plug_in(self):
        calls = []

        def limiter():
            calls.append(1)

        app = create_app(search_client=self.search, job_store=self.store, rate_limiter=limiter, run_worker=False)
        c = TestClient(app)
        c.post("/v1/audit", json={"records": [{"name": "A"}]}, headers=KEY)
        c.get("/v1/reviews", headers=KEY)
        self.assertEqual(len(calls), 2)


@patch.dict(os.environ, {"API_KEYS": "test-key,other", "API_AUTH_DISABLED": ""})
class ReviewApiTests(unittest.TestCase):
    STRONG_RANI = {
        "link": "https://www.linkedin.com/in/rani-ayu-99/",
        "title": "Rani Ayu - Data Analyst - Bank XYZ | LinkedIn",
        "snippet": "Lokasi: Bandung",
    }

    def setUp(self):
        self.store = JobStore(":memory:")
        search = RoutingSearch(routes={"Rani Ayu": [WEAK, self.STRONG_RANI]})
        self.app = create_app(search_client=search, job_store=self.store)

    def tearDown(self):
        self.store.close()

    def _job_with_reviews(self, c, n=1):
        records = [{"name": "Rani Ayu", "ref": f"r{i}"} for i in range(n)]
        job_id = c.post("/v1/jobs", json={"records": records, "options": {"threshold": 100}}, headers=KEY).json()["id"]
        wait_done(c, job_id)
        return job_id

    def test_list_accept_with_url_updates_results_and_logs_decision(self):
        with TestClient(self.app) as c:
            job_id = self._job_with_reviews(c, n=2)
            listing = c.get("/v1/reviews", headers=KEY).json()
            self.assertEqual(listing["total"], 2)
            review = listing["items"][0]
            self.assertEqual(review["job_id"], job_id)
            self.assertEqual(review["record"]["name"], "Rani Ayu")
            self.assertGreaterEqual(len(review["candidates"]), 2)
            self.assertNotIn("raw_result", review["candidates"][0])
            self.assertEqual(c.get("/v1/reviews", headers=OTHER).json()["total"], 0)

            r = c.post(
                f"/v1/reviews/{review['id']}",
                json={"decision": "accept", "url": "https://www.linkedin.com/in/rani-ayu-99/", "note": "same person"},
                headers=KEY,
            )
            self.assertEqual(r.status_code, 200, r.text)
            self.assertEqual(r.json()["status"], "accepted")
            self.assertEqual(r.json()["decision"]["chosen_url"], "https://www.linkedin.com/in/rani-ayu-99/")

            again = c.post(f"/v1/reviews/{review['id']}", json={"decision": "reject"}, headers=KEY)
            self.assertEqual(again.status_code, 409)

            rows = results_rows(c, job_id)
            row = rows[review["index"]]
            self.assertEqual(row["item_status"], "ENRICHED")
            self.assertEqual(row["url_source"], "review")
            self.assertEqual(row["company"], "Bank XYZ")
            self.assertIn("Reviewer: same person", row["notes"])

            self.assertEqual(c.get("/v1/reviews", headers=KEY).json()["total"], 1)
            self.assertEqual(c.get("/v1/reviews?status=accepted", headers=KEY).json()["total"], 1)
            self.assertEqual(c.get(f"/v1/reviews?status=all&job_id={job_id}", headers=KEY).json()["total"], 2)

        log = self.store.decision_log()
        self.assertEqual(len(log), 1)
        self.assertEqual(log[0]["decision"], "accepted")
        self.assertEqual(log[0]["threshold"], 100)
        self.assertIsNotNone(log[0]["best_score"])
        self.assertIn("https://www.linkedin.com/in/rani-ayu-99/", log[0]["reasons"])

    def test_reject_and_validation(self):
        with TestClient(self.app) as c:
            job_id = self._job_with_reviews(c)
            review = c.get("/v1/reviews", headers=KEY).json()["items"][0]
            bad_url = c.post(
                f"/v1/reviews/{review['id']}", json={"decision": "accept", "url": "https://x.com"}, headers=KEY
            )
            self.assertEqual(bad_url.status_code, 422)
            self.assertEqual(
                c.post(f"/v1/reviews/{review['id']}", json={"decision": "maybe"}, headers=KEY).status_code, 422
            )
            self.assertEqual(
                c.post(f"/v1/reviews/{review['id']}", json={"decision": "reject"}, headers=OTHER).status_code, 404
            )
            r = c.post(f"/v1/reviews/{review['id']}", json={"decision": "reject"}, headers=KEY)
            self.assertEqual(r.json()["status"], "rejected")
            self.assertEqual(results_rows(c, job_id)[0]["item_status"], "REJECTED")
        self.assertEqual(self.store.decision_log()[0]["decision"], "rejected")


class WorkerResumeTests(unittest.TestCase):
    def test_interrupted_job_resumes_without_redoing_finished_items(self):
        from alumni_sync.core.matching import DEFAULT_INSTITUTION
        from alumni_sync.jobs.worker import JobWorker

        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "jobs.sqlite3")
            store = JobStore(path)
            job = store.create_job("o", [{"name": "Budi Santoso"}, {"name": "Rani Ayu"}], {})
            store.claim_next_job()  # simulate a crash mid-job: status stays 'running'
            store.save_item_result(job.id, 0, "COMPLETE", {"note": "done before crash"})
            store.close()

            store = JobStore(path)
            search = RoutingSearch()

            async def run():
                worker = JobWorker(store, lambda: search, DEFAULT_INSTITUTION, idle_poll_seconds=0.01)
                worker.start()
                for _ in range(200):
                    if store.get_job(job.id).status == "completed":
                        break
                    await asyncio.sleep(0.01)
                await worker.stop()

            asyncio.run(run())
            self.assertEqual(store.get_job(job.id).status, "completed")
            self.assertEqual(store.get_item(job.id, 0).result, {"note": "done before crash"})
            self.assertEqual(store.get_item(job.id, 1).status, "NO_CANDIDATE")
            self.assertFalse(any("Budi" in q for q in search.queries))
            store.close()


if __name__ == "__main__":
    unittest.main()
