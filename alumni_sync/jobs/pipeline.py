"""Per-record batch pipeline: audit, then match (if no URL), then enrich (if fields are missing).

Pure orchestration over `alumni_sync.core`; no storage or HTTP here, so it is easy to test
and to reuse from another worker (arq, Celery) later.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from ..core.audit import audit_record
from ..core.extract import extract_profile_fields
from ..core.matching import AsyncSearchFn, alookup_profile, amatch_record
from ..core.models import AlumniRecord, Candidate, InstitutionProfile, ProfileFields
from ..core.text import normalize_value

# Item statuses, in roughly the order a record can reach them.
COMPLETE = "COMPLETE"  # already had URL + company + role; no search spent
ENRICHED = "ENRICHED"  # company/role filled from search metadata
PARTIAL = "PARTIAL"  # profile found, but metadata lacked company/role
NOT_INDEXED = "NOT_INDEXED"  # known URL not found in the search index
NEEDS_REVIEW = "NEEDS_REVIEW"  # best candidate scored under the threshold; waiting in the review queue
NO_CANDIDATE = "NO_CANDIDATE"  # no LinkedIn profile found
URL_MISMATCH = "URL_MISMATCH"  # input URL looks like someone else's profile; skipped, as in the CLI
REJECTED = "REJECTED"  # a reviewer rejected every candidate
ERROR = "ERROR"  # search provider failed for this record

RESULT_FIELDS = [
    "index",
    "ref",
    "name",
    "student_id",
    "item_status",
    "audit_status",
    "linkedin_url",
    "url_source",
    "match_score",
    "status",
    "company",
    "role",
    "location",
    "review_id",
    "notes",
]

CANDIDATES_FOR_REVIEW = 5


@dataclass
class RecordOutcome:
    status: str
    result: dict[str, Any]
    review: dict[str, Any] | None = None  # set when the record should enter the review queue


def record_from_input(data: dict[str, Any], index: int) -> tuple[AlumniRecord, str, str]:
    """Returns (record, raw_company, ref) from a stored AlumniIn dict."""
    fields = {k: v for k, v in data.items() if k in AlumniRecord.__dataclass_fields__ and k != "source_ref"}
    raw_company = str(fields.get("company", ""))
    rec = AlumniRecord(**{k: normalize_value(str(v)) for k, v in fields.items()}, source_ref=str(index))
    return rec, raw_company, str(data.get("ref", ""))


def candidate_to_dict(c: Candidate) -> dict[str, Any]:
    return {
        "url": c.url,
        "title": c.title,
        "snippet": c.snippet,
        "score": c.score,
        "reasons": c.reasons,
        "raw_result": c.raw_result,
    }


def apply_fields(result: dict[str, Any], fields: ProfileFields) -> bool:
    """Fills result fields from search metadata without blanking known values. True if company/role found."""
    for key in ("company", "role", "location"):
        value = getattr(fields, key)
        if value:
            result[key] = value
    if fields.status:
        result["status"] = fields.status
    if fields.provenance:
        result.setdefault("provenance", {}).update(fields.provenance)
    return bool(fields.company or fields.role)


async def process_record(
    data: dict[str, Any],
    index: int,
    *,
    search: AsyncSearchFn,
    institution: InstitutionProfile,
    threshold: int,
    refresh: bool = False,
) -> RecordOutcome:
    rec, raw_company, ref = record_from_input(data, index)
    audit = audit_record(rec, raw_company=raw_company)
    result: dict[str, Any] = {
        "index": index,
        "ref": ref,
        "name": rec.name,
        "student_id": rec.student_id,
        "audit_status": audit.status,
        "linkedin_url": audit.linkedin_url,
        "url_source": "input" if audit.linkedin_url else "",
        "match_score": None,
        **audit.cleaned,
        "notes": list(audit.notes),
    }

    if audit.status == URL_MISMATCH:
        result["notes"].append(audit.detail)
        return RecordOutcome(URL_MISMATCH, result)

    has_job = bool(result["company"] and result["role"])
    if audit.linkedin_url and has_job and not refresh:
        return RecordOutcome(COMPLETE, result)

    try:
        if not audit.linkedin_url:
            match = await amatch_record(rec, search=search, institution=institution, threshold=threshold)
            if match.status == "NO_CANDIDATE" or match.best is None:
                return RecordOutcome(NO_CANDIDATE, result)
            result["match_score"] = match.best.score
            if match.status == "NEEDS_REVIEW":
                result["notes"].append(f"Best candidate scored {match.best.score} (< {threshold}); sent to review")
                review = {
                    "threshold": threshold,
                    "record": {**data, "index": index},
                    "candidates": [candidate_to_dict(c) for c in match.candidates[:CANDIDATES_FOR_REVIEW]],
                }
                return RecordOutcome(NEEDS_REVIEW, result, review=review)
            result["linkedin_url"] = match.best.url
            result["url_source"] = "matched"
            found = apply_fields(result, extract_profile_fields(match.best.raw_result, existing_status=rec.status))
            return RecordOutcome(ENRICHED if found else PARTIAL, result)

        raw = await alookup_profile(audit.linkedin_url, rec.name, search=search)
    except Exception as exc:  # noqa: BLE001 - provider/network failure: record it, keep the job going
        result["notes"].append(f"Search provider error: {type(exc).__name__}")
        return RecordOutcome(ERROR, result)

    if raw is None:
        result["notes"].append("Profile not found in search index")
        return RecordOutcome(NOT_INDEXED, result)
    found = apply_fields(result, extract_profile_fields(raw, existing_status=result["status"]))
    if not found:
        result["notes"].append("Search metadata lacked role/company")
    return RecordOutcome(ENRICHED if found else PARTIAL, result)
