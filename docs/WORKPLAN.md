# Work plan: turning alumni-linkedin-sync into an API

Two agents build this in parallel. Each one owns separate files, so their work never conflicts.

## Ownership

| Area | Owner | Branch |
|---|---|---|
| `alumni_sync/core/` (models, matching, extraction, audit, status) | Claude | `claude/trusting-davinci-taz361` |
| `alumni_sync/adapters/` (Google Sheets, CSV, column mapping) | Claude | same |
| `sync_alumni_linkedin.py` (CLI + legacy sync search providers + browser fallback) | Claude | same |
| `alumni_sync/api/` (FastAPI app, routes, auth, schemas) | Claude | same |
| `tests/test_core_*.py`, `tests/test_api_*.py` | Claude | same |
| `alumni_sync/search/` (async providers, client, cache) | Gemini | `gemini/search-and-ops` |
| `Dockerfile`, `docker-compose.yml`, `.dockerignore`, deploy config | Gemini | same |
| `.github/workflows/` (CI: tests + ruff) | Gemini | same |
| `tests/test_search_*.py` | Gemini | same |
| `pyproject.toml` / `requirements*.txt` | Gemini proposes; Claude merges | — |
| `README.md` API section | Gemini writes it after the API routes are in place | — |

**Contract files.** Change these only by agreement:
`alumni_sync/core/models.py` and `alumni_sync/search/base.py`.

## Phases

### Phase 0: refactor (Claude) — DONE
- Move pure logic out of `sync_alumni_linkedin.py` into `alumni_sync/core/`.
- Make the institution configurable through `InstitutionProfile` instead of hard-coding UI/TK/TB.
- Move Sheets and CSV I/O into `alumni_sync/adapters/`.
- Keep `sync_alumni_linkedin.py` as a thin shim, so the existing CLI and its 12 tests still pass unchanged.
- Result: CLI output is byte-identical on a sample CSV; core tests are in `tests/test_core.py`.
- Core entry points for search: `core.matching.afind_candidates(..., search=client.search)` and
  `amatch_record(...)` take any `async (query) -> list[SearchResult]`. The old synchronous providers stay in
  `sync_alumni_linkedin.py` until `DefaultSearchClient` lands; then Claude switches the CLI to it.

### Phase 1A: search layer (Gemini, can start now)
- Async `httpx` providers that implement `SearchProvider`: `serpapi.py`, `google_cse.py`, `brave.py`.
  Bing is retired; do not port it.
- `client.py`: `DefaultSearchClient` implementing `SearchClient`, with a `from_env()` classmethod that builds the configured providers + cache (the API calls it automatically when the module exists). It tries configured providers in order and retries 429/5xx with exponential backoff and jitter.
- `cache.py`: a SQLite TTL cache keyed by `(provider, query, num)`. Default TTL 30 days, set through `SEARCH_CACHE_TTL_DAYS`.
- Normalize results exactly as `search/base.py` describes. Keep `pagemap` and `rich_snippet` unchanged.
- Tests use mocked HTTP only; no real API calls in CI.

### Phase 1B: API (Claude) — DONE
- Run: `pip install -r requirements-api.txt` then `API_KEYS=dev uvicorn alumni_sync.api.app:app --reload`; docs at `/docs`.
- Until `alumni_sync.search.client` exists, the API uses `api/search_backend.py:LegacySearchClient`
  (wraps the CLI's sync providers in a thread). Claude removes it after merging Phase 1A.
- Tests: `tests/test_api.py` (fake search client, no network).
- `POST /v1/audit`, `POST /v1/match`, `POST /v1/enrich`, `GET /healthz`.
- API key auth through the `X-API-Key` header, read from the `API_KEYS` environment variable.
- Wire the API to `SearchClient` through dependency injection; tests use a fake client.

### Phase 1C: ops (Gemini, after Phase 1A)
- Dockerfile that runs `uvicorn alumni_sync.api.app:app`, plus docker-compose with a volume for the cache DB.
- GitHub Actions running `python -m unittest discover -s tests` and `ruff check`.

### Phase 2 (split TBD)
- Batch jobs (`POST /v1/jobs`, arq + Redis), webhooks, review queue with feedback stored.

## Handoff rules
- Gemini opens PRs into `claude/trusting-davinci-taz361`; it does not push there directly.
- Do not edit files the other agent owns. If you need a change there, describe it in the PR.
- Never commit `.env`, `service_account.json` or `session.json`.
