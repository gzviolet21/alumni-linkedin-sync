"""Batch jobs and the review queue.

POST /v1/jobs            records as JSON, or a CSV upload (multipart `file` or raw text/csv body)
GET  /v1/jobs/{id}       progress and per-status counts
GET  /v1/jobs/{id}/results.csv
GET  /v1/reviews         low-confidence matches waiting for a human
POST /v1/reviews/{id}    accept (optionally picking a candidate) or reject; stored for scoring tuning

Jobs and reviews are scoped to the API key that created them.
"""

from __future__ import annotations

import csv
import hashlib
import io
import json
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from pydantic import ValidationError

from ..core.extract import extract_profile_fields
from ..jobs.pipeline import ENRICHED, PARTIAL, REJECTED, RESULT_FIELDS, apply_fields
from ..jobs.store import Job, JobStore, Review, ReviewConflict
from . import schemas as s
from .auth import require_api_key

MAX_UPLOAD_BYTES = 5 * 1024 * 1024
MAX_RECORDS = 5000

# CSV header aliases -> AlumniIn field. Headers are matched case-insensitively, spaces/dashes as underscores.
CSV_ALIASES = {
    "nama": "name",
    "alumni_name": "name",
    "full_name": "name",
    "npm": "student_id",
    "nim": "student_id",
    "id": "student_id",
    "angkatan": "cohort",
    "prodi": "program",
    "linkedin": "linkedin_url",
    "linkedin_profile": "linkedin_url",
    "url": "linkedin_url",
    "internship_company": "known_company",
    "perusahaan": "company",
    "position": "role",
    "posisi": "role",
    "title": "role",
    "city": "location",
    "kota": "location",
}
_ALUMNI_FIELDS = set(s.AlumniIn.model_fields)


def owner_of(api_key: str) -> str:
    """Stable, non-reversible owner id for an API key (keys are never stored)."""
    return hashlib.sha256(api_key.encode()).hexdigest()[:16]


def _norm_header(h: str) -> str:
    key = h.strip().lower().replace(" ", "_").replace("-", "_")
    return CSV_ALIASES.get(key, key)


def parse_csv_records(raw: bytes) -> list[dict[str, str]]:
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise HTTPException(422, "CSV must be UTF-8 encoded.") from exc
    reader = csv.reader(io.StringIO(text))
    try:
        header = next(reader)
    except StopIteration as exc:
        raise HTTPException(422, "CSV is empty.") from exc
    columns = [_norm_header(h) for h in header]
    if "name" not in columns:
        raise HTTPException(422, "CSV needs a 'name' column (aliases: nama, full_name, alumni_name).")
    records = []
    for row in reader:
        if not any(cell.strip() for cell in row):
            continue
        rec = {col: cell.strip() for col, cell in zip(columns, row) if col in _ALUMNI_FIELDS and cell.strip()}
        records.append(rec)
    return records


def _form_options(form: Any) -> dict[str, Any]:
    opts: dict[str, Any] = {}
    if form.get("threshold") not in (None, ""):
        opts["threshold"] = form.get("threshold")
    if form.get("refresh") not in (None, ""):
        opts["refresh"] = str(form.get("refresh")).lower() in ("1", "true", "yes", "on")
    if form.get("institution") not in (None, ""):
        try:
            opts["institution"] = json.loads(form.get("institution"))
        except json.JSONDecodeError as exc:
            raise HTTPException(422, "institution must be a JSON object.") from exc
    return opts


def _validation_error(exc: ValidationError) -> HTTPException:
    errors = [{"loc": list(e["loc"]), "msg": e["msg"]} for e in exc.errors(include_url=False)]
    return HTTPException(422, errors)


async def read_job_request(request: Request) -> s.JobCreateRequest:
    ctype = request.headers.get("content-type", "").split(";")[0].strip().lower()
    if int(request.headers.get("content-length") or 0) > MAX_UPLOAD_BYTES:
        raise HTTPException(413, f"Request body exceeds {MAX_UPLOAD_BYTES // (1024 * 1024)} MB.")

    try:
        if ctype == "application/json":
            try:
                payload = await request.json()
            except json.JSONDecodeError as exc:
                raise HTTPException(422, "Body is not valid JSON.") from exc
            return s.JobCreateRequest.model_validate(payload)

        if ctype == "multipart/form-data":
            async with request.form() as form:
                upload = form.get("file")
                if upload is None or isinstance(upload, str):
                    raise HTTPException(422, "Multipart upload needs a 'file' field with the CSV.")
                raw = await upload.read(MAX_UPLOAD_BYTES + 1)
                if len(raw) > MAX_UPLOAD_BYTES:
                    raise HTTPException(413, "CSV file is too large.")
                options = _form_options(form)
                webhook_url = str(form.get("webhook_url") or "")
        elif ctype in ("text/csv", "application/csv", "text/plain"):
            raw = await request.body()
            if len(raw) > MAX_UPLOAD_BYTES:
                raise HTTPException(413, "CSV body is too large.")
            options = _form_options(request.query_params)
            webhook_url = request.query_params.get("webhook_url", "")
        else:
            raise HTTPException(415, "Send application/json, multipart/form-data (file=...), or text/csv.")

        records = parse_csv_records(raw)
        if not records:
            raise HTTPException(422, "CSV has no data rows.")
        return s.JobCreateRequest.model_validate(
            {"records": records, "options": options, "webhook_url": webhook_url}
        )
    except ValidationError as exc:
        raise _validation_error(exc) from exc


def job_out(job: Job) -> s.JobOut:
    return s.JobOut(
        id=job.id,
        status=job.status,
        total=job.total,
        processed=job.processed,
        counts={k: v for k, v in job.counts.items()},
        options=job.options,
        webhook_url=job.webhook_url,
        created_at=job.created_at,
        started_at=job.started_at,
        finished_at=job.finished_at,
        error=job.error,
        results_url=f"/v1/jobs/{job.id}/results.csv",
    )


def review_out(r: Review) -> s.ReviewOut:
    return s.ReviewOut(
        id=r.id,
        job_id=r.job_id,
        index=r.item_index,
        status=r.status,
        threshold=r.threshold,
        record={k: v for k, v in r.record.items() if k in _ALUMNI_FIELDS},
        candidates=[
            s.CandidateOut(url=c["url"], title=c["title"], snippet=c["snippet"], score=c["score"], reasons=c["reasons"])
            for c in r.candidates
        ],
        created_at=r.created_at,
        decided_at=r.decided_at,
        decision=s.ReviewDecisionOut(**r.decision) if r.decision else None,
    )


def build_router(
    get_store: Any,
    get_search: Any,
    notify_worker: Any,
    protected: list[Any],
) -> APIRouter:
    router = APIRouter(dependencies=protected)

    @router.post(
        "/v1/jobs",
        response_model=s.JobOut,
        status_code=202,
        tags=["jobs"],
        openapi_extra={
            "requestBody": {
                "required": True,
                "content": {
                    "application/json": {"schema": {"$ref": "#/components/schemas/JobCreateRequest"}},
                    "multipart/form-data": {
                        "schema": {
                            "type": "object",
                            "required": ["file"],
                            "properties": {
                                "file": {"type": "string", "format": "binary", "description": "CSV with a 'name' column"},
                                "threshold": {"type": "integer"},
                                "refresh": {"type": "boolean"},
                                "institution": {"type": "string", "description": "InstitutionIn as JSON"},
                                "webhook_url": {"type": "string"},
                            },
                        }
                    },
                    "text/csv": {"schema": {"type": "string"}},
                },
            }
        },
    )
    async def create_job(request: Request, api_key: str = Depends(require_api_key)) -> s.JobOut:
        """Queue audit + match + enrich for many records. Poll GET /v1/jobs/{id}, then fetch results.csv.

        Records that already have a URL, company and role are only audited (no search spend) unless
        `options.refresh` is true. Low-confidence matches go to the review queue.
        """
        body = await read_job_request(request)
        get_search(request)  # 503 now if no search provider, instead of failing every record later
        store: JobStore = get_store(request)
        job = store.create_job(
            owner_of(api_key),
            [r.model_dump(exclude_defaults=True) for r in body.records],
            body.options.model_dump(exclude_none=True),
            webhook_url=body.webhook_url,
        )
        notify_worker(request)
        return job_out(job)

    def _job_or_404(request: Request, job_id: str, api_key: str) -> Job:
        job = get_store(request).get_job(job_id, owner=owner_of(api_key))
        if job is None:
            raise HTTPException(404, "Job not found.")
        return job

    @router.get("/v1/jobs/{job_id}", response_model=s.JobOut, tags=["jobs"])
    def get_job(job_id: str, request: Request, api_key: str = Depends(require_api_key)) -> s.JobOut:
        return job_out(_job_or_404(request, job_id, api_key))

    @router.get(
        "/v1/jobs/{job_id}/results.csv",
        tags=["jobs"],
        response_class=Response,
        responses={200: {"content": {"text/csv": {}}}},
    )
    def job_results(job_id: str, request: Request, api_key: str = Depends(require_api_key)) -> Response:
        """One row per input record, in input order. Rows still processing show item_status=PENDING."""
        job = _job_or_404(request, job_id, api_key)
        buf = io.StringIO()
        writer = csv.DictWriter(buf, fieldnames=RESULT_FIELDS, extrasaction="ignore")
        writer.writeheader()
        for item in get_store(request).list_items(job.id):
            row = {
                "index": item.index,
                "ref": item.input.get("ref", ""),
                "name": item.input.get("name", ""),
                "student_id": item.input.get("student_id", ""),
                **item.result,
                "item_status": item.status,
            }
            notes = row.get("notes")
            row["notes"] = "; ".join(notes) if isinstance(notes, list) else (notes or "")
            if row.get("match_score") is None:
                row["match_score"] = ""
            writer.writerow(row)
        return Response(
            content=buf.getvalue(),
            media_type="text/csv; charset=utf-8",
            headers={"Content-Disposition": f'attachment; filename="job-{job.id}-results.csv"'},
        )

    @router.get("/v1/reviews", response_model=s.ReviewList, tags=["reviews"])
    def list_reviews(
        request: Request,
        api_key: str = Depends(require_api_key),
        status: s.ReviewStatusFilter = Query("pending"),
        job_id: str | None = Query(None, max_length=64),
        limit: int = Query(50, ge=1, le=200),
        offset: int = Query(0, ge=0),
    ) -> s.ReviewList:
        items, total = get_store(request).list_reviews(
            owner_of(api_key),
            status=None if status == "all" else status,
            job_id=job_id,
            limit=limit,
            offset=offset,
        )
        return s.ReviewList(total=total, items=[review_out(r) for r in items])

    @router.post("/v1/reviews/{review_id}", response_model=s.ReviewOut, tags=["reviews"])
    def decide_review(
        review_id: str,
        body: s.ReviewDecisionIn,
        request: Request,
        api_key: str = Depends(require_api_key),
    ) -> s.ReviewOut:
        """Accept a candidate (the best one unless `url` names another) or reject them all.

        Accepting fills the job row from that candidate's search metadata, with no new search call.
        Each decision is logged with the candidate scores and reasons for tuning the matcher.
        """
        store: JobStore = get_store(request)
        review = store.get_review(review_id, owner=owner_of(api_key))
        if review is None:
            raise HTTPException(404, "Review not found.")
        if review.status != "pending":
            raise HTTPException(409, f"Review was already {review.status}.")

        item = store.get_item(review.job_id, review.item_index)
        result = dict(item.result) if item else {}
        notes = list(result.get("notes", []))
        chosen = None
        if body.decision == "accept":
            if not review.candidates:
                raise HTTPException(422, "This review has no candidates to accept.")
            if body.url:
                chosen = next((c for c in review.candidates if c["url"] == body.url), None)
                if chosen is None:
                    raise HTTPException(422, "url must be one of the review's candidate URLs.")
            else:
                chosen = review.candidates[0]
            result["linkedin_url"] = chosen["url"]
            result["url_source"] = "review"
            result["match_score"] = chosen["score"]
            found = apply_fields(
                result, extract_profile_fields(chosen.get("raw_result") or {}, existing_status=result.get("status", ""))
            )
            notes.append("Accepted in review")
            item_status = ENRICHED if found else PARTIAL
        else:
            notes.append("Rejected in review")
            item_status = REJECTED
        if body.note:
            notes.append(f"Reviewer: {body.note}")
        result["notes"] = notes

        try:
            store.decide_review(
                review_id,
                decision="accepted" if body.decision == "accept" else "rejected",
                chosen=chosen,
                note=body.note,
                item_status=item_status,
                item_result=result,
            )
        except ReviewConflict as exc:
            raise HTTPException(409, f"Review was already {exc}.") from exc
        updated = store.get_review(review_id)
        assert updated is not None
        return review_out(updated)

    return router
