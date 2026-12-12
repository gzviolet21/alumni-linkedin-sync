"""Keyword lists and status vocabularies shared by core logic."""

from __future__ import annotations


PLACEHOLDER_VALUES = {"nan", "none", "null", "n/a", "-", "--"}


RETRYABLE_HTTP_STATUSES = {429, 500, 502, 503, 504}


TERMINAL_MATCH_STATUSES = {"NO_CANDIDATE", "NEEDS_REVIEW", "LOW_CONFIDENCE", "URL_MISMATCH"}


TERMINAL_SCRAPE_STATUSES = {"OK", "PARTIAL", "ERROR", "SKIPPED", "BLOCKED_AUTHWALL"}


EDUCATION_KEYWORDS = (
    "universitas indonesia",
    "university of indonesia",
    "university of infonesia",
    "university",
    "universitas",
    "institut teknologi",
    "sekolah tinggi",
    "politeknik",
    "faculty of",
    "fakultas",
    "departemen teknik",
    "bioprocess engineering",
    "chemical engineering",
    "fresh graduate",
    "freshgraduate",
    "undergraduate",
)


GRADUATE_STUDY_KEYWORDS = (
    "master student",
    "master's student",
    "msc ",
    "ms student",
    "graduate student",
    "doctoral",
    "phd",
    "ph.d",
    "mahasiswa magister",
    "mahasiswa s2",
    "mahasiswa s3",
    "postgraduate",
    "(s2)",
    "(s3)",
)


ACADEMIC_STAFF_KEYWORDS = (
    "lecturer",
    "dosen",
    "professor",
    "research assistant",
    "teaching assistant",
    "researcher",
    "peneliti",
    "postdoctoral",
)


WRONG_MAJOR_KEYWORDS = (
    "computer science student",
    "broadcasting communication",
    "global telecommunications & technology leader",
)
