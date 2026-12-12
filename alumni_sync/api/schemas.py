"""Request/response models for the public API."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field

from ..core.models import InstitutionProfile

Str200 = Field(default="", max_length=200)


class InstitutionIn(BaseModel):
    name: str = Field(min_length=2, max_length=200)
    aliases: list[str] = Field(default_factory=list, max_length=20)
    search_aliases: list[str] = Field(default_factory=list, max_length=5)
    program_keywords: dict[str, list[str]] = Field(default_factory=dict, max_length=20)

    def to_profile(self) -> InstitutionProfile:
        return InstitutionProfile(**self.model_dump())


class AlumniIn(BaseModel):
    name: str = Field(min_length=1, max_length=200)
    student_id: str = Str200
    cohort: str = Str200
    program: str = Str200
    linkedin_url: str = Field(default="", max_length=500)
    known_company: str = Str200
    status: str = Str200
    company: str = Str200
    role: str = Field(default="", max_length=500)
    location: str = Str200
    ref: str = Field(default="", max_length=100, description="Your own identifier, echoed back.")


# --- audit -----------------------------------------------------------------

class AuditRequest(BaseModel):
    records: list[AlumniIn] = Field(min_length=1, max_length=5000)


class CleanedFields(BaseModel):
    status: str
    company: str
    role: str
    location: str


class AuditItem(BaseModel):
    index: int
    ref: str
    status: Literal["URL_MISMATCH", "AUTO_CLEANED", "NEEDS_DISCOVERY", "NEEDS_ENRICHMENT", "COMPLETE"]
    detail: str
    linkedin_url: str
    cleaned: CleanedFields
    notes: list[str]


class DuplicateId(BaseModel):
    student_id: str
    indexes: list[int]


class AuditResponse(BaseModel):
    summary: dict[str, int]
    duplicates: list[DuplicateId]
    results: list[AuditItem]


# --- match / enrich --------------------------------------------------------

class ProfileFieldsOut(BaseModel):
    profile_name: str
    company: str
    role: str
    location: str
    status: str
    provenance: dict[str, str]


class CandidateOut(BaseModel):
    url: str
    title: str
    snippet: str
    score: int
    reasons: list[str]


class MatchRequest(BaseModel):
    name: str = Field(min_length=2, max_length=200)
    program: str = Str200
    known_company: str = Str200
    threshold: int = Field(default=72, ge=0, le=100)
    institution: InstitutionIn | None = None
    max_candidates: int = Field(default=5, ge=1, le=20)


class MatchResponse(BaseModel):
    status: Literal["MATCHED", "NEEDS_REVIEW", "NO_CANDIDATE"]
    best: CandidateOut | None
    candidates: list[CandidateOut]
    fields: ProfileFieldsOut | None = Field(
        default=None, description="Profile fields from the best candidate's search result, when MATCHED."
    )


class EnrichRequest(BaseModel):
    linkedin_url: str = Field(min_length=10, max_length=500)
    name: str = Str200
    existing_status: str = Str200


class EnrichResponse(BaseModel):
    linkedin_url: str
    status: Literal["OK", "PARTIAL", "NOT_INDEXED", "URL_MISMATCH"]
    fields: ProfileFieldsOut | None
    note: str = ""
