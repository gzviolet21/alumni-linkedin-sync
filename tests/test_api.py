import os
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient

from alumni_sync.api.app import create_app

PROFILE = {
    "link": "https://id.linkedin.com/in/budi-santoso-12345?trk=x",
    "title": "Budi Santoso - Process Engineer - PT Pertamina (Persero) | LinkedIn",
    "snippet": "Lokasi: Jakarta · Universitas Indonesia Teknik Kimia",
    "provider": "fake",
}
KEY = {"X-API-Key": "test-key"}


class FakeSearch:
    def __init__(self, results=None, providers=("fake",), error=None):
        self.results = [PROFILE] if results is None else results
        self.providers = list(providers)
        self.error = error
        self.queries: list[str] = []

    async def search(self, query, *, num=5):
        self.queries.append(query)
        if self.error:
            raise self.error
        return self.results

    def configured_providers(self):
        return self.providers


def client_for(search=None) -> TestClient:
    return TestClient(create_app(search_client=search or FakeSearch()))


@patch.dict(os.environ, {"API_KEYS": "test-key,other", "API_AUTH_DISABLED": ""})
class AuthTests(unittest.TestCase):
    def test_healthz_is_public(self):
        self.assertEqual(client_for().get("/healthz").status_code, 200)

    def test_missing_and_wrong_key(self):
        c = client_for()
        body = {"records": [{"name": "Andi"}]}
        self.assertEqual(c.post("/v1/audit", json=body).status_code, 401)
        self.assertEqual(c.post("/v1/audit", json=body, headers={"X-API-Key": "nope"}).status_code, 401)
        self.assertEqual(c.post("/v1/audit", json=body, headers=KEY).status_code, 200)

    @patch.dict(os.environ, {"API_KEYS": ""})
    def test_no_keys_configured_rejects(self):
        r = client_for().post("/v1/audit", json={"records": [{"name": "Andi"}]}, headers=KEY)
        self.assertEqual(r.status_code, 401)


@patch.dict(os.environ, {"API_KEYS": "test-key"})
class AuditEndpointTests(unittest.TestCase):
    def test_audit_statuses_and_duplicates(self):
        records = [
            {"name": "Andi Wijaya", "student_id": "1", "ref": "row-5"},
            {"name": "Siti Aminah", "student_id": "1", "linkedin_url": "https://www.linkedin.com/in/johndoe"},
            {
                "name": "Budi Santoso",
                "linkedin_url": "linkedin.com/in/budi-santoso",
                "company": "nan",
                "role": "Process Engineer @Pertamina | UI",
            },
        ]
        r = client_for().post("/v1/audit", json={"records": records}, headers=KEY)
        self.assertEqual(r.status_code, 200)
        data = r.json()
        self.assertEqual([x["status"] for x in data["results"]], ["NEEDS_DISCOVERY", "URL_MISMATCH", "AUTO_CLEANED"])
        self.assertEqual(data["results"][0]["ref"], "row-5")
        self.assertEqual(data["results"][2]["cleaned"]["company"], "Pertamina")
        self.assertEqual(data["duplicates"], [{"student_id": "1", "indexes": [0, 1]}])
        self.assertEqual(data["summary"]["URL_MISMATCH"], 1)

    def test_audit_validation(self):
        r = client_for().post("/v1/audit", json={"records": []}, headers=KEY)
        self.assertEqual(r.status_code, 422)


@patch.dict(os.environ, {"API_KEYS": "test-key"})
class MatchEndpointTests(unittest.TestCase):
    def test_matched_returns_fields_and_reasons(self):
        r = client_for().post(
            "/v1/match", json={"name": "Budi Santoso", "program": "TK", "known_company": "Pertamina"}, headers=KEY
        )
        self.assertEqual(r.status_code, 200)
        data = r.json()
        self.assertEqual(data["status"], "MATCHED")
        self.assertEqual(data["best"]["url"], "https://www.linkedin.com/in/budi-santoso-12345/")
        self.assertTrue(data["best"]["reasons"])
        self.assertEqual(data["fields"]["company"], "PT Pertamina (Persero)")

    def test_custom_institution_in_request(self):
        fake = FakeSearch(results=[])
        body = {"name": "Rani Ayu", "institution": {"name": "Institut Teknologi Bandung"}}
        r = client_for(fake).post("/v1/match", json=body, headers=KEY)
        self.assertEqual(r.json()["status"], "NO_CANDIDATE")
        self.assertTrue(any("Institut Teknologi Bandung" in q for q in fake.queries))
        self.assertFalse(any("Universitas Indonesia" in q for q in fake.queries))

    def test_high_threshold_needs_review(self):
        r = client_for().post("/v1/match", json={"name": "Budi Santoso", "threshold": 100}, headers=KEY)
        self.assertEqual(r.json()["status"], "NEEDS_REVIEW")
        self.assertIsNone(r.json()["fields"])

    def test_no_provider_is_503(self):
        r = client_for(FakeSearch(providers=())).post("/v1/match", json={"name": "Budi Santoso"}, headers=KEY)
        self.assertEqual(r.status_code, 503)

    def test_provider_error_is_502(self):
        fake = FakeSearch(error=RuntimeError("boom"))
        r = client_for(fake).post("/v1/match", json={"name": "Budi Santoso"}, headers=KEY)
        self.assertEqual(r.status_code, 502)


@patch.dict(os.environ, {"API_KEYS": "test-key"})
class EnrichEndpointTests(unittest.TestCase):
    URL = "https://www.linkedin.com/in/budi-santoso-12345/"

    def test_ok(self):
        r = client_for().post("/v1/enrich", json={"linkedin_url": self.URL, "name": "Budi Santoso"}, headers=KEY)
        data = r.json()
        self.assertEqual(data["status"], "OK")
        self.assertEqual(data["fields"]["role"], "Process Engineer")
        self.assertEqual(data["fields"]["status"], "Kerja")

    def test_not_indexed(self):
        r = client_for(FakeSearch(results=[])).post("/v1/enrich", json={"linkedin_url": self.URL}, headers=KEY)
        self.assertEqual(r.json()["status"], "NOT_INDEXED")

    def test_mismatch_skips_search(self):
        fake = FakeSearch()
        r = client_for(fake).post(
            "/v1/enrich", json={"linkedin_url": "https://www.linkedin.com/in/johndoe", "name": "Siti Aminah"}, headers=KEY
        )
        self.assertEqual(r.json()["status"], "URL_MISMATCH")
        self.assertEqual(fake.queries, [])

    def test_non_profile_url_rejected(self):
        r = client_for().post("/v1/enrich", json={"linkedin_url": "https://example.com/someone"}, headers=KEY)
        self.assertEqual(r.status_code, 422)


class LifespanTests(unittest.TestCase):
    def test_aclose_called_on_shutdown(self):
        closed = []

        class Closable(FakeSearch):
            async def aclose(self):
                closed.append(True)

        with TestClient(create_app(search_client=Closable())) as c:
            c.get("/healthz")
        self.assertEqual(closed, [True])

    def test_client_without_aclose_is_fine(self):
        with TestClient(create_app(search_client=FakeSearch())) as c:
            self.assertEqual(c.get("/healthz").status_code, 200)


if __name__ == "__main__":
    unittest.main()
