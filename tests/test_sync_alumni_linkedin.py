import argparse
import unittest
from unittest.mock import MagicMock, patch

import requests
from gspread.exceptions import APIError as GSpreadAPIError

import sync_alumni_linkedin as sync


def _make_gspread_error(status_code: int, message: str = "Quota exceeded") -> GSpreadAPIError:
    resp = requests.Response()
    resp.status_code = status_code
    resp._content = f'{{"error": {{"code": {status_code}, "message": "{message}"}}}}'.encode("utf-8")
    return GSpreadAPIError(resp)


def _make_row(**overrides: str) -> list[str]:
    row = [""] * 26
    row[sync.COL_NPM - 1] = "1906300001"
    row[sync.COL_NAME - 1] = "Budi Santoso"
    for col_idx_str, val in overrides.items():
        col_idx = getattr(sync, col_idx_str)
        row[col_idx - 1] = val
    return row


class SearchMetadataExtractionTests(unittest.TestCase):
    def test_extracts_google_cse_pagemap_indonesian_profile(self) -> None:
        result = {
            "link": "https://id.linkedin.com/in/budi-santoso-12345?trk=public_profile",
            "title": "Budi Santoso - Process Engineer - PT Pertamina (Persero) | LinkedIn",
            "snippet": "Lihat profil Budi Santoso di LinkedIn, komunitas profesional...",
            "pagemap": {
                "metatags": [
                    {
                        "og:title": "Budi Santoso - Process Engineer - PT Pertamina (Persero) | LinkedIn",
                        "og:description": (
                            "Pengalaman: PT Pertamina (Persero) · Pendidikan: Universitas Indonesia · "
                            "Lokasi: Jakarta Selatan · 500+ koneksi di LinkedIn."
                        ),
                    }
                ]
            },
        }
        profile = sync.extract_profile_from_search_result(result)
        self.assertEqual(profile["profile_name"], "Budi Santoso")
        self.assertEqual(profile["role"], "Process Engineer")
        self.assertEqual(profile["company"], "PT Pertamina (Persero)")
        self.assertEqual(profile["location"], "Jakarta Selatan")
        self.assertEqual(
            sync.clean_linkedin_url(result["link"]),
            "https://www.linkedin.com/in/budi-santoso-12345/",
        )

    def test_extracts_role_at_company_and_english_description(self) -> None:
        result = {
            "link": "https://www.linkedin.com/in/siti-aminah/",
            "title": "Siti Aminah - Supply Chain Analyst at Unilever Indonesia | LinkedIn",
            "snippet": (
                "Experience: Unilever Indonesia · Education: Universitas Indonesia · "
                "Location: Greater Jakarta Area · 500+ connections on LinkedIn."
            ),
        }
        profile = sync.extract_profile_from_search_result(result)
        self.assertEqual(profile["role"], "Supply Chain Analyst")
        self.assertEqual(profile["company"], "Unilever Indonesia")
        self.assertEqual(profile["location"], "Greater Jakarta Area")

    def test_extracts_serpapi_rich_snippet_extensions(self) -> None:
        result = {
            "link": "https://www.linkedin.com/in/andi-wijaya/",
            "title": "Andi Wijaya | LinkedIn",
            "snippet": "Chemical Engineering graduate from Universitas Indonesia.",
            "rich_snippet": {
                "top": {
                    "extensions": [
                        "Cilegon, Banten, Indonesia",
                        "Production Supervisor",
                        "PT Chandra Asri Pacific Tbk",
                    ]
                }
            },
        }
        profile = sync.extract_profile_from_search_result(result)
        self.assertEqual(profile["location"], "Cilegon, Banten, Indonesia")
        self.assertEqual(profile["role"], "Production Supervisor")
        self.assertEqual(profile["company"], "PT Chandra Asri Pacific Tbk")

    def test_ignores_university_only_headline_as_employer(self) -> None:
        result = {
            "link": "https://www.linkedin.com/in/fresh-grad/",
            "title": "Rina Putri - Universitas Indonesia | LinkedIn",
            "snippet": "Pendidikan: Universitas Indonesia · Lokasi: Depok, Jawa Barat",
        }
        profile = sync.extract_profile_from_search_result(result)
        self.assertEqual(profile["company"], "")
        self.assertEqual(profile["role"], "")
        self.assertEqual(profile["location"], "Depok, Jawa Barat")
        self.assertEqual(
            sync.infer_employment_status(profile["role"], profile["company"]),
            "Belum Diketahui",
        )

    def test_detects_graduate_student_as_s2_s3(self) -> None:
        result = {
            "link": "https://www.linkedin.com/in/grad-student/",
            "title": "Dimas Pratama - Master Student - Delft University of Technology | LinkedIn",
            "snippet": "Location: Delft, Netherlands",
        }
        profile = sync.extract_profile_from_search_result(result)
        self.assertEqual(profile["role"], "Master Student")
        self.assertEqual(profile["company"], "Delft University of Technology")
        self.assertEqual(
            sync.infer_employment_status(profile["role"], profile["company"]),
            "S2/S3",
        )

    def test_detects_url_name_mismatch_and_cleans_at_company_headline(self) -> None:
        self.assertIsNotNone(
            sync.detect_url_name_mismatch(
                "BIANCA FABIOLA ZAFIRA MARTAWARDAYA",
                "https://www.linkedin.com/in/haiqasabrinaramadhani100",
            )
        )
        self.assertIsNone(
            sync.detect_url_name_mismatch(
                "MUHAMMAD DAFFA BRYANT PUTRAPRASETYO",
                "https://www.linkedin.com/in/mdaffabryantp",
            )
        )
        row = _make_row(
            COL_STATUS="Belum Diketahui",
            COL_COMPANY="nan",
            COL_ROLE="Innovation Planning @Unilever | Bioprocess Engineering Fresh Graduate at University of Indonesia",
        )
        cleaned, notes = sync.clean_existing_row_fields(row)
        self.assertEqual(cleaned["company"], "Unilever")
        self.assertEqual(cleaned["role"], "Innovation Planning")
        self.assertEqual(cleaned["status"], "Kerja")
        self.assertTrue(notes)

    def test_prodi_aware_queries_for_bioprocess(self) -> None:
        queries = sync.build_queries("Adella Nazwa", "ParagonCorp", prodi="TB Reguler")
        joined = " ".join(queries)
        self.assertIn("Bioprocess Engineering", joined)
        self.assertIn("Teknik Bioproses", joined)


class SheetsBatchAndRetryTests(unittest.TestCase):
    def test_retries_429_and_succeeds(self) -> None:
        calls = {"count": 0}
        sleeps: list[float] = []

        def flaky_op() -> str:
            calls["count"] += 1
            if calls["count"] < 3:
                raise _make_gspread_error(429)
            return "ok"

        result = sync.with_sheets_retry(
            flaky_op,
            max_retries=4,
            initial_backoff=1.0,
            sleep_fn=sleeps.append,
        )
        self.assertEqual(result, "ok")
        self.assertEqual(calls["count"], 3)
        self.assertEqual(len(sleeps), 2)

    def test_does_not_retry_non_retryable_400(self) -> None:
        def bad_request() -> None:
            raise _make_gspread_error(400, "Invalid range")

        with self.assertRaises(GSpreadAPIError):
            sync.with_sheets_retry(bad_request, max_retries=3, sleep_fn=lambda _: None)

    def test_batch_writer_flushes_at_batch_threshold(self) -> None:
        ws = MagicMock()
        writer = sync.SheetBatchWriter(ws, dry_run=False, batch_rows=2, sleep_fn=lambda _: None)

        writer.queue(5, "H5:H5", [["https://www.linkedin.com/in/a/"]])
        writer.queue(5, "U5:Z5", [["summary", 85, "MATCHED", "OK", "2026-11-27", "note"]])
        writer.maybe_flush()
        ws.batch_update.assert_not_called()

        writer.queue(6, "X6:Z6", [["OK", "2026-11-27", "note2"]])
        writer.maybe_flush()
        ws.batch_update.assert_called_once()
        sent_payload = ws.batch_update.call_args[0][0]
        self.assertEqual(len(sent_payload), 3)
        self.assertEqual(writer.total_flushes, 1)


def _run_coro(coro):
    """Drives an async coroutine that performs no real socket I/O without spinning up an event loop."""
    try:
        while True:
            coro.send(None)
    except StopIteration as stop:
        return stop.value


class CircuitBreakerAndPipelineTests(unittest.TestCase):
    def test_authwall_detection(self) -> None:
        self.assertTrue(sync.is_authwall_or_challenge("https://www.linkedin.com/authwall?trk=bf"))
        self.assertTrue(sync.is_authwall_or_challenge("https://www.linkedin.com/checkpoint/challenge/123"))
        self.assertTrue(sync.is_authwall_or_challenge("https://www.linkedin.com/in/foo/", "Security Verification | LinkedIn"))
        self.assertFalse(sync.is_authwall_or_challenge("https://www.linkedin.com/in/budi-santoso/", "Budi Santoso | LinkedIn"))

    def test_process_row_search_mode_enriches_without_browser(self) -> None:
        ws = MagicMock()
        writer = sync.SheetBatchWriter(ws, dry_run=False, batch_rows=10)
        row = _make_row(COL_INTERNSHIP_COMPANY="Pertamina")
        args = argparse.Namespace(discover_only=False, dry_run=False)

        fake_candidate = sync.Candidate(
            url="https://www.linkedin.com/in/budi-santoso/",
            title="Budi Santoso - Process Engineer - PT Pertamina (Persero) | LinkedIn",
            snippet="Universitas Indonesia Teknik Kimia",
            score=90,
            raw_result={
                "link": "https://www.linkedin.com/in/budi-santoso/",
                "title": "Budi Santoso - Process Engineer - PT Pertamina (Persero) | LinkedIn",
                "snippet": "Lokasi: Jakarta · Pengalaman: PT Pertamina (Persero)",
            },
        )

        with patch.object(sync, "find_candidates", return_value=[fake_candidate]):
            status = _run_coro(
                sync.process_row(
                    writer=writer,
                    row_number=5,
                    row=row,
                    args=args,
                    threshold=72,
                    mode="search",
                    browser_session=None,
                )
            )

        self.assertEqual(status, "ENRICHED_SEARCH")
        writer.flush()
        ws.batch_update.assert_called_once()
        ranges = {item["range"]: item["values"] for item in ws.batch_update.call_args[0][0]}
        self.assertIn("H5:H5", ranges)
        self.assertIn("L5:T5", ranges)
        self.assertIn("U5:Z5", ranges)
        self.assertEqual(ranges["L5:T5"][0][0], "Kerja")
        self.assertEqual(ranges["L5:T5"][0][1], "PT Pertamina (Persero)")
        self.assertEqual(ranges["L5:T5"][0][2], "Process Engineer")
        self.assertEqual(ranges["L5:T5"][0][3], "Jakarta")


if __name__ == "__main__":
    unittest.main()
