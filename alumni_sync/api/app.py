"""FastAPI service: offline audit, profile matching and enrichment from search metadata."""

from __future__ import annotations

from collections import Counter
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

from dotenv import load_dotenv
from fastapi import Depends, FastAPI, HTTPException, Request

from ..config import env_int
from ..core.audit import audit_record
from ..core.extract import extract_profile_fields
from ..core.matching import DEFAULT_INSTITUTION, alookup_profile, amatch_record
from ..core.models import AlumniRecord, Candidate, InstitutionProfile, ProfileFields
from ..core.text import clean_linkedin_url, detect_url_name_mismatch, normalize_value
from ..jobs.store import JobStore
from ..jobs.worker import JobHook, JobWorker
from ..rate_limit import build_rate_limiter
from ..webhooks import build_webhook_hook
from . import schemas as s
from .auth import require_api_key
from .jobs_routes import build_router as build_jobs_router
from .search_backend import build_default_search_client

API_VERSION = "0.2.0"


def _candidate_out(c: Candidate) -> s.CandidateOut:
    return s.CandidateOut(url=c.url, title=c.title, snippet=c.snippet, score=c.score, reasons=c.reasons)


def _fields_out(f: ProfileFields) -> s.ProfileFieldsOut:
    return s.ProfileFieldsOut(
        profile_name=f.profile_name,
        company=f.company,
        role=f.role,
        location=f.location,
        status=f.status,
        provenance=f.provenance,
    )


def create_app(
    search_client: Any | None = None,
    institution: InstitutionProfile = DEFAULT_INSTITUTION,
    *,
    job_store: JobStore | None = None,
    job_hooks: list[JobHook] | None = None,
    rate_limiter: Any | None = None,
    run_worker: bool = True,
) -> FastAPI:
    """`search_client` must provide `async search(query, *, num=5)` and `configured_providers()`.

    If it also has `async aclose()`, that is awaited on shutdown.

    Plug-in points:
    - `job_hooks`: async callables awaited with each finished `Job` (webhook delivery goes here).
      More can be appended later via `app.state.job_worker.hooks`.
    - `rate_limiter`: a FastAPI dependency added to every protected route, after API key auth.
    - `job_store`: defaults to SQLite at JOBS_DB_PATH (data/jobs.sqlite3).
    """

    def resolve_store(app: FastAPI) -> JobStore:
        if app.state.job_store is None:
            app.state.job_store = JobStore.from_env()
            app.state.owns_job_store = True
        return app.state.job_store

    def resolve_search(app: FastAPI) -> Any:
        client = app.state.search_client
        if client is None:
            client = app.state.search_client = build_default_search_client()
        return client

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        worker = None
        if run_worker:
            worker = JobWorker(
                resolve_store(app),
                lambda: resolve_search(app),
                app.state.institution,
                concurrency=env_int("JOB_CONCURRENCY", 2),
                hooks=job_hooks,
            )
            app.state.job_worker = worker
            worker.start()
        try:
            yield
        finally:
            if worker is not None:
                await worker.stop()
            if app.state.owns_job_store and app.state.job_store is not None:
                app.state.job_store.close()
            client = app.state.search_client
            aclose = getattr(client, "aclose", None)
            if aclose is not None:
                await aclose()

    app = FastAPI(
        lifespan=lifespan,
        title="Alumni Career Sync API",
        version=API_VERSION,
        description="Match alumni to public LinkedIn profiles and extract career fields from search metadata. "
        "Never logs in to or scrapes LinkedIn.",
    )
    app.state.search_client = search_client
    app.state.institution = institution
    app.state.job_store = job_store
    app.state.owns_job_store = False
    app.state.job_worker = None

    protected = [Depends(require_api_key)]
    if rate_limiter is not None:
        protected.append(Depends(rate_limiter))

    def get_search(request: Request) -> Any:
        client = resolve_search(request.app)
        if not client.configured_providers():
            raise HTTPException(503, "No search provider is configured on this server.")
        return client

    async def guarded(call: Any) -> Any:
        try:
            return await call
        except HTTPException:
            raise
        except Exception as exc:  # provider/network failure
            raise HTTPException(502, f"Search provider error: {type(exc).__name__}") from exc

    @app.get("/healthz", tags=["meta"])
    def healthz() -> dict[str, str]:
        return {"status": "ok", "version": API_VERSION}

    @app.post("/v1/audit", response_model=s.AuditResponse, tags=["audit"], dependencies=protected)
    def audit(body: s.AuditRequest) -> s.AuditResponse:
        """Offline checks and cleanup. Makes no search calls, so it costs nothing to run."""
        results: list[s.AuditItem] = []
        ids: dict[str, list[int]] = {}
        for i, rec_in in enumerate(body.records):
            data = rec_in.model_dump(exclude={"ref"})
            raw_company = data["company"]
            rec = AlumniRecord(**{k: normalize_value(v) for k, v in data.items()}, source_ref=str(i))
            r = audit_record(rec, raw_company=raw_company)
            results.append(
                s.AuditItem(
                    index=i,
                    ref=rec_in.ref,
                    status=r.status,
                    detail=r.detail,
                    linkedin_url=r.linkedin_url,
                    cleaned=s.CleanedFields(**r.cleaned),
                    notes=r.notes,
                )
            )
            if rec.student_id:
                ids.setdefault(rec.student_id, []).append(i)
        return s.AuditResponse(
            summary=dict(Counter(item.status for item in results)),
            duplicates=[s.DuplicateId(student_id=k, indexes=v) for k, v in ids.items() if len(v) > 1],
            results=results,
        )

    @app.post("/v1/match", response_model=s.MatchResponse, tags=["match"], dependencies=protected)
    async def match(body: s.MatchRequest, request: Request) -> s.MatchResponse:
        """Find the alumnus's LinkedIn profile via search. Uses up to ~5 search queries."""
        client = get_search(request)
        inst = body.institution.to_profile() if body.institution else request.app.state.institution
        record = AlumniRecord(name=body.name, program=body.program, known_company=body.known_company)
        result = await guarded(
            amatch_record(record, search=client.search, institution=inst, threshold=body.threshold)
        )
        fields = None
        if result.status == "MATCHED" and result.best and result.best.raw_result:
            fields = _fields_out(extract_profile_fields(result.best.raw_result))
        return s.MatchResponse(
            status=result.status,
            best=_candidate_out(result.best) if result.best else None,
            candidates=[_candidate_out(c) for c in result.candidates[: body.max_candidates]],
            fields=fields,
        )

    @app.post("/v1/enrich", response_model=s.EnrichResponse, tags=["enrich"], dependencies=protected)
    async def enrich(body: s.EnrichRequest, request: Request) -> s.EnrichResponse:
        """Current role/company/location for a known profile URL, from indexed search metadata."""
        url = clean_linkedin_url(body.linkedin_url)
        if "linkedin.com/in/" not in url:
            raise HTTPException(422, "linkedin_url must be a linkedin.com/in/ profile URL.")
        if body.name:
            mismatch = detect_url_name_mismatch(body.name, url)
            if mismatch:
                return s.EnrichResponse(linkedin_url=url, status="URL_MISMATCH", fields=None, note=mismatch)

        client = get_search(request)
        raw = await guarded(alookup_profile(url, body.name, search=client.search))
        if raw is None:
            return s.EnrichResponse(
                linkedin_url=url, status="NOT_INDEXED", fields=None, note="Profile not found in search index."
            )
        fields = extract_profile_fields(raw, existing_status=body.existing_status)
        has_job = bool(fields.company or fields.role)
        return s.EnrichResponse(
            linkedin_url=url,
            status="OK" if has_job else "PARTIAL",
            fields=_fields_out(fields),
            note="" if has_job else "Search metadata lacked role/company.",
        )

    def notify_worker(request: Request) -> None:
        worker = request.app.state.job_worker
        if worker is not None:
            worker.notify()

    app.include_router(
        build_jobs_router(lambda r: resolve_store(r.app), get_search, notify_worker, protected)
    )

    # POST /v1/jobs reads its body by hand (JSON or CSV), so publish its JSON schema explicitly.
    base_openapi = app.openapi

    def openapi() -> dict[str, Any]:
        if app.openapi_schema is None:
            schema = base_openapi()
            body = s.JobCreateRequest.model_json_schema(ref_template="#/components/schemas/{model}")
            components = schema.setdefault("components", {}).setdefault("schemas", {})
            for name, sub in body.pop("$defs", {}).items():
                components.setdefault(name, sub)
            components["JobCreateRequest"] = body
            app.openapi_schema = schema
        return app.openapi_schema

    app.openapi = openapi  # type: ignore[method-assign]
    return app


load_dotenv()
app = create_app(
    job_hooks=[build_webhook_hook()],
    rate_limiter=build_rate_limiter(),
)
