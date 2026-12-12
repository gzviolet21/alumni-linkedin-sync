"""Offline quality checks and cleanup for alumni records (no network calls)."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Literal

from .constants import PLACEHOLDER_VALUES
from .extract import infer_employment_status
from .models import AlumniRecord
from .text import (
    _is_ex_role,
    _looks_like_education_only,
    _split_role_at_company,
    clean_linkedin_url,
    detect_url_name_mismatch,
)

AuditStatus = Literal["URL_MISMATCH", "AUTO_CLEANED", "NEEDS_DISCOVERY", "NEEDS_ENRICHMENT", "COMPLETE"]


def clean_fields(
    status: str,
    company: str,
    role: str,
    location: str,
    raw_company: str = "",
) -> tuple[dict[str, str], list[str]]:
    """Normalizes noisy fields ('nan', unparsed '@Company' headlines, company-in-city)."""
    notes: list[str] = []

    if raw_company.strip().lower() in PLACEHOLDER_VALUES and raw_company.strip() != "":
        notes.append("Cleared literal 'nan' company placeholder")

    # Fix location accidentally set to company name (e.g., "Wuhuan Engineering Co.")
    loc_norm = location.lower().rstrip(".")
    if location and company and len(loc_norm) >= 8 and company.lower().startswith(loc_norm):
        location = ""
        notes.append("Cleared company name mistakenly placed in Kota/Negara")

    # Parse raw headline dumped into Posisi/Role (e.g., "Innovation Planning @Unilever | Bioprocess...")
    if role and ("|" in role or " @ " in role or re.search(r"\s@[A-Za-z]", role) or " at " in role.lower()):
        first_clause = role.split("|")[0].strip()
        if _is_ex_role(first_clause):
            notes.append("Headline starts with past experience ('Ex-...'); needs verification")
        else:
            parsed_role, parsed_company = _split_role_at_company(first_clause)
            if parsed_role and parsed_company and not _looks_like_education_only(parsed_company, parsed_role):
                if parsed_role != role:
                    role = parsed_role
                    notes.append("Extracted clean role from headline")
                if not company:
                    company = parsed_company
                    notes.append(f"Extracted company '{parsed_company}' from headline")
            elif _looks_like_education_only(first_clause, ""):
                if not company and status == "Kerja":
                    status = "Belum Diketahui"
                    notes.append("Reset status from 'Kerja' to 'Belum Diketahui' (education-only headline)")

    # If status was 'Belum Diketahui' but we extracted a valid company + role, promote to Kerja
    inferred = infer_employment_status(role, company, status)
    if status in {"", "Belum Diketahui"} and inferred != status and company:
        status = inferred
        notes.append(f"Updated status to '{status}'")

    return {"status": status, "company": company, "role": role, "location": location}, notes


@dataclass
class AuditResult:
    status: AuditStatus
    detail: str
    linkedin_url: str
    cleaned: dict[str, str]
    notes: list[str] = field(default_factory=list)


def audit_record(record: AlumniRecord, raw_company: str = "") -> AuditResult:
    """Classifies one record. `raw_company` is the unnormalized company cell, if known."""
    linkedin_url = clean_linkedin_url(record.linkedin_url)
    cleaned, notes = clean_fields(record.status, record.company, record.role, record.location, raw_company)

    mismatch = detect_url_name_mismatch(record.name, linkedin_url, record.role) if linkedin_url else None
    if mismatch:
        return AuditResult("URL_MISMATCH", mismatch, linkedin_url, cleaned, notes)
    if notes:
        return AuditResult("AUTO_CLEANED", "; ".join(notes), linkedin_url, cleaned, notes)
    if not linkedin_url:
        return AuditResult("NEEDS_DISCOVERY", "Missing LinkedIn URL", linkedin_url, cleaned, notes)
    if not cleaned["company"] or not cleaned["role"]:
        return AuditResult("NEEDS_ENRICHMENT", "Has URL, missing company/role", linkedin_url, cleaned, notes)
    return AuditResult("COMPLETE", "", linkedin_url, cleaned, notes)


def find_duplicate_ids(records: list[AlumniRecord]) -> list[tuple[str, list[str]]]:
    """Returns (student_id, [source_ref, ...]) for IDs that appear more than once."""
    seen: dict[str, list[str]] = {}
    for rec in records:
        if rec.student_id:
            seen.setdefault(rec.student_id, []).append(rec.source_ref)
    return [(sid, refs) for sid, refs in seen.items() if len(refs) > 1]
