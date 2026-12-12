import asyncio
import unittest

from alumni_sync.core.audit import audit_record, find_duplicate_ids
from alumni_sync.core.extract import extract_profile_fields
from alumni_sync.core.matching import (
    afind_candidates,
    amatch_record,
    build_queries,
    classify_match,
    score_candidate_detailed,
)
from alumni_sync.core.models import AlumniRecord, Candidate, InstitutionProfile

ITB = InstitutionProfile(
    name="Institut Teknologi Bandung",
    aliases=["ITB"],
    program_keywords={"TM": ["Teknik Mesin", "Mechanical Engineering"]},
)

PROFILE_RESULT = {
    "link": "https://id.linkedin.com/in/budi-santoso-12345?trk=x",
    "title": "Budi Santoso - Process Engineer - PT Pertamina (Persero) | LinkedIn",
    "snippet": "Lokasi: Jakarta · Universitas Indonesia Teknik Kimia",
    "provider": "fake",
}


class InstitutionProfileTests(unittest.TestCase):
    def test_custom_institution_queries(self) -> None:
        queries = build_queries("Rani Ayu", "", prodi="TM", institution=ITB)
        self.assertIn('site:linkedin.com/in "Rani Ayu" "Institut Teknologi Bandung"', queries)
        self.assertIn('site:linkedin.com/in "Rani Ayu" "Mechanical Engineering"', queries)
        self.assertFalse(any("Universitas Indonesia" in q for q in queries))

    def test_unknown_program_falls_back_to_first(self) -> None:
        queries = build_queries("Rani Ayu", "", prodi="XX", institution=ITB)
        self.assertTrue(any("Teknik Mesin" in q for q in queries))

    def test_score_reasons(self) -> None:
        score, reasons = score_candidate_detailed(
            "Rani Ayu", "Rani Ayu - Engineer | LinkedIn linkedin.com/in/rani", "ITB Teknik Mesin", "", ITB
        )
        self.assertEqual(score, 55 + 10 + 15 + 10)
        self.assertTrue(any("institution" in r for r in reasons))


class MatchingTests(unittest.TestCase):
    def test_classify(self) -> None:
        self.assertEqual(classify_match([]).status, "NO_CANDIDATE")
        low = Candidate(url="u", title="t", snippet="s", score=50)
        self.assertEqual(classify_match([low], threshold=72).status, "NEEDS_REVIEW")
        high = Candidate(url="u", title="t", snippet="s", score=90)
        self.assertEqual(classify_match([high], threshold=72).status, "MATCHED")

    def test_async_find_dedupes_and_ranks(self) -> None:
        calls: list[str] = []

        async def fake_search(query: str) -> list[dict]:
            calls.append(query)
            return [PROFILE_RESULT, {"link": "https://example.com/x", "title": "", "snippet": ""}]

        cands = asyncio.run(afind_candidates("Budi Santoso", "Pertamina", "TK", search=fake_search))
        self.assertEqual(len(cands), 1)
        self.assertEqual(cands[0].url, "https://www.linkedin.com/in/budi-santoso-12345/")
        self.assertGreaterEqual(len(calls), 4)

    def test_amatch_record(self) -> None:
        async def fake_search(query: str) -> list[dict]:
            return [PROFILE_RESULT]

        rec = AlumniRecord(name="Budi Santoso", program="TK", known_company="Pertamina")
        result = asyncio.run(amatch_record(rec, search=fake_search))
        self.assertEqual(result.status, "MATCHED")


class ExtractTests(unittest.TestCase):
    def test_profile_fields_with_provenance(self) -> None:
        fields = extract_profile_fields(PROFILE_RESULT)
        self.assertEqual(fields.role, "Process Engineer")
        self.assertEqual(fields.company, "PT Pertamina (Persero)")
        self.assertEqual(fields.status, "Kerja")
        self.assertEqual(fields.provenance["role"], "title")


class AuditTests(unittest.TestCase):
    def test_statuses(self) -> None:
        self.assertEqual(audit_record(AlumniRecord(name="Andi")).status, "NEEDS_DISCOVERY")
        mismatch = AlumniRecord(name="Siti Aminah", linkedin_url="https://www.linkedin.com/in/johndoe")
        self.assertEqual(audit_record(mismatch).status, "URL_MISMATCH")
        cleaned = AlumniRecord(
            name="Budi Santoso",
            linkedin_url="linkedin.com/in/budi-santoso",
            role="Process Engineer @Pertamina | UI",
        )
        result = audit_record(cleaned, raw_company="nan")
        self.assertEqual(result.status, "AUTO_CLEANED")
        self.assertEqual(result.cleaned["company"], "Pertamina")

    def test_duplicates(self) -> None:
        recs = [
            AlumniRecord(name="a", student_id="1", source_ref="5"),
            AlumniRecord(name="b", student_id="1", source_ref="9"),
            AlumniRecord(name="c", student_id="2", source_ref="6"),
        ]
        self.assertEqual(find_duplicate_ids(recs), [("1", ["5", "9"])])


if __name__ == "__main__":
    unittest.main()
