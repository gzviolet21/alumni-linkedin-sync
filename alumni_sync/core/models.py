"""Shared, storage-agnostic data models.

CONTRACT FILE: both workstreams depend on these shapes. Change them only by
agreement (see docs/WORKPLAN.md).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Literal

EmploymentStatus = Literal["Kerja", "S2/S3", "Wirausaha", "Gap Year", "Belum Diketahui"]
MatchStatus = Literal["MATCHED", "NEEDS_REVIEW", "NO_CANDIDATE", "LOW_CONFIDENCE", "URL_MISMATCH"]


@dataclass
class InstitutionProfile:
    """Replaces the hard-coded UI / TK / TB assumptions."""

    name: str  # e.g. "Universitas Indonesia"
    aliases: list[str] = field(default_factory=list)  # alternate names that count as a match, e.g. ["University of Indonesia"]
    search_aliases: list[str] = field(default_factory=list)  # extra query terms, e.g. ["DTK UI"]
    # Program code prefix -> keywords. The first entry is the fallback when a record's program matches none.
    program_keywords: dict[str, list[str]] = field(default_factory=dict)  # {"TK": ["Teknik Kimia", ...]}


@dataclass
class AlumniRecord:
    """One alumnus, independent of any sheet layout."""

    name: str
    student_id: str = ""
    cohort: str = ""  # angkatan
    program: str = ""  # prodi, e.g. "TK" / "TB"
    linkedin_url: str = ""
    known_company: str = ""
    status: str = ""
    company: str = ""
    role: str = ""
    location: str = ""
    source_ref: str = ""  # adapter-specific locator, e.g. sheet row number


@dataclass
class Candidate:
    url: str
    title: str
    snippet: str
    score: int
    reasons: list[str] = field(default_factory=list)
    raw_result: dict[str, Any] = field(default_factory=dict)


@dataclass
class ProfileFields:
    profile_name: str = ""
    company: str = ""
    role: str = ""
    location: str = ""
    status: str = ""
    provenance: dict[str, str] = field(default_factory=dict)  # field -> "metatag" | "title" | "rich_snippet" | "snippet"


@dataclass
class MatchResult:
    status: MatchStatus
    best: Candidate | None
    candidates: list[Candidate]


@dataclass
class EnrichmentResult:
    linkedin_url: str
    fields: ProfileFields
    scrape_status: Literal["OK", "PARTIAL", "ERROR", "SKIPPED"]
    note: str = ""
