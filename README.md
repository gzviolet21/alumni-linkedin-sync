# Alumni LinkedIn Sync

Python automation for keeping a Google Sheets alumni tracker current **without fighting LinkedIn's anti-bot restrictions**.

By default, the pipeline runs in **Search-First mode (`--mode search`)**: it discovers likely LinkedIn profile URLs via official Search APIs (SerpAPI, Google Custom Search, or Bing), scores candidate confidence, and extracts current **role, company, location, and employment status** directly from indexed search metadata (`pagemap` / `metatags` / `rich_snippet` / title & snippet patterns)—requiring **zero LinkedIn login, zero browser scraping, and zero account ban risk**.

For edge cases where search snippets omit job details, an opt-in **Playwright fallback (`--mode hybrid` or `--mode browser`)** reuses a single browser session and includes an **authwall/challenge circuit-breaker** that immediately pauses browser scraping to protect your LinkedIn account.

## Why It Matters

Alumni databases decay quickly across hundreds of rows, while direct browser scraping against LinkedIn is fragile and risks account restrictions. This project turns manual alumni tracking into a resilient data pipeline with:

- **Zero-Browser Default (`--mode search`)**: Extracts structured career fields straight from Search API metadata.
- **Confidence Review Gates**: Ambiguous matches (`score < MATCH_THRESHOLD`) go to `NEEDS_REVIEW` columns instead of overwriting clean data.
- **Batched Google Sheets Writes + Retry/Backoff**: Buffers row updates into `batch_update` calls and retries `429` / `5xx` responses with exponential backoff so large sheets never crash mid-run.
- **Opt-In Browser Circuit-Breaker**: Reuses one browser context across rows and halts browser automation immediately if LinkedIn serves a login wall or verification screen.

## Sheet Layout

The script expects the main alumni worksheet (`DATABASE` by default, data starting on row 5) to use this layout:

| Column | Field |
| --- | --- |
| `B` / `C` | Student ID (`NPM`) / Alumni Name |
| `H` | LinkedIn URL |
| `I` | Known / Internship Company (used as a search & scoring signal) |
| `L` | Current status (`Kerja`, `Studi Lanjut`, `Belum Diketahui`) |
| `M` | Company / institution |
| `N` | Position / role |
| `O` | City / country |
| `S` | Data source (`LinkedIn`) |
| `T` | Updated date |
| `U:Z` | Candidate summary, confidence score, match status, enrichment status, last checked date, and notes |

## Setup

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
Copy-Item .env.example .env
```

Update `.env` with:

- `SPREADSHEET_ID` and `GOOGLE_SERVICE_ACCOUNT_FILE` (Google Cloud service-account JSON).
- At least one search provider key (`SERPAPI_API_KEY`, `GOOGLE_SEARCH_API_KEY` + `GOOGLE_SEARCH_CX`, or `BING_SEARCH_API_KEY`).

*(Optional — only if you plan to use `--mode hybrid` or `--mode browser`)*:

```powershell
pip install -r requirements-browser.txt
python -m playwright install chromium
python .\create_linkedin_session.py
```

## Usage

Run in default **Search-First mode** (no LinkedIn browser automation):

```powershell
python .\sync_alumni_linkedin.py --limit 25
```

Preview planned sheet updates without writing:

```powershell
python .\sync_alumni_linkedin.py --dry-run --limit 20
```

Find and score profile URLs without enriching job fields:

```powershell
python .\sync_alumni_linkedin.py --discover-only --limit 20
```

Retry only incomplete rows (`PARTIAL`, `ERROR`, `BLOCKED_AUTHWALL`) using Hybrid mode:

```powershell
python .\sync_alumni_linkedin.py --mode hybrid --retry-incomplete --limit 15
```

Force a full refresh across all alumni rows with custom Sheets batch size:

```powershell
python .\sync_alumni_linkedin.py --force --batch-size 20
```

## Running Tests

```powershell
python -m unittest discover -s tests -v
```

## Safety Behavior

- Clean, recently checked rows are skipped by default (`ONLY_STALE_AFTER_DAYS=60`).
- Low-confidence candidates are marked `NEEDS_REVIEW` without touching columns `H` or `L:T`.
- Existing non-empty sheet values (`company`, `role`, `location`) are preserved whenever an extracted field is blank.
- Uncommitted buffered sheet updates are automatically flushed in a `finally` block if a run stops early.
- Local credentials and session files (`.env`, `service_account.json`, `session.json`) are excluded via `.gitignore`.

## HTTP API

The repository also exposes a FastAPI service (`alumni_sync.api.app:app`) for offline auditing, single-record matching/enrichment, batch jobs, and human review workflows—backed by an async search client (`alumni_sync.search.DefaultSearchClient`) with SQLite TTL caching.

### Running Locally

```powershell
pip install -r requirements-api.txt
$env:API_KEYS="dev-key"
uvicorn alumni_sync.api.app:app --reload --port 8080
```

Interactive OpenAPI documentation is available at `/docs` and `/openapi.json`.

### Running with Docker

```bash
docker compose up --build
```

The Compose stack serves the API on port `8080` and persists SQLite state in two named volumes:
- `search_cache` mounted at `/data` (`SEARCH_CACHE_PATH=/data/search.sqlite`)
- `jobs_data` mounted at `/app/data` (`JOBS_DB_PATH=/app/data/jobs.sqlite3`)

### Authentication

Every endpoint except `GET /healthz` requires an `X-API-Key` header matching one of the comma-separated keys in `API_KEYS` (checked in constant time). If `API_KEYS` is empty, all protected requests return `401` unless `API_AUTH_DISABLED=1` is set for local development.

Batch jobs and review items are scoped to a SHA-256 prefix of the `X-API-Key` that created them.

### Endpoints

| Method & Path | Description |
| --- | --- |
| `GET /healthz` | Public health check returning `{"status": "ok", "version": ...}`. |
| `POST /v1/audit` | Offline validation, URL/name mismatch checks, and field cleanup (`records`, up to 5000). Makes zero search calls. |
| `POST /v1/match` | Discover and score LinkedIn profile candidates for one alumnus (`name`, optional `program`, `known_company`, `threshold`, `institution`). |
| `POST /v1/enrich` | Look up current role, company, location, and employment status for a known `linkedin_url` via indexed search metadata. |
| `POST /v1/jobs` | Queue an async batch job (`202 Accepted`). Accepts `application/json`, `multipart/form-data` (`file=` CSV), or raw `text/csv`, plus optional `webhook_url`. |
| `GET /v1/jobs/{id}` | Poll batch job status (`queued`, `running`, `completed`, `failed`), processed count, and per-status counts. |
| `GET /v1/jobs/{id}/results.csv` | Download job results as CSV in input order (`PENDING` for unfinished rows). |
| `GET /v1/reviews` | List low-confidence matches queued for review (`status=pending\|accepted\|rejected\|all`, `job_id`, `limit`, `offset`). |
| `POST /v1/reviews/{id}` | Record a `accept` (optional candidate `url`) or `reject` decision, update the job row, and append to `review_decisions`. |

### Search Providers & Caching

`DefaultSearchClient.from_env()` queries configured async `httpx` providers in order (`serpapi` → `google_cse` → `brave`), retrying `429`/`5xx` and transport errors with exponential backoff and jitter (up to 3 retries), and caching results in SQLite keyed by `(provider, query, num)`.

| Variable | Default | Purpose |
| --- | --- | --- |
| `SERPAPI_API_KEY` | — | Enables `SerpApiProvider` (`serpapi`). |
| `GOOGLE_SEARCH_API_KEY`, `GOOGLE_SEARCH_CX` | — | Enables `GoogleCSEProvider` (`google_cse`). |
| `BRAVE_SEARCH_API_KEY` | — | Enables `BraveSearchProvider` (`brave`). |
| `SEARCH_CACHE_PATH` | `.cache/search.sqlite` | SQLite database path for cached search results. |
| `SEARCH_CACHE_TTL_DAYS` | `30` | Cache TTL in days for non-empty search results (`0` disables). |
| `SEARCH_CACHE_NEGATIVE_TTL_DAYS` | `3` | Cache TTL in days for empty `[]` search results (`0` disables). |

### Batch Jobs, Webhooks, and Rate Limiting

`create_app(...)` in `alumni_sync/api/app.py` exposes plug-in hooks for webhook delivery and per-key rate limiting:

```python
from alumni_sync.api.app import create_app
from alumni_sync.rate_limit import build_rate_limiter
from alumni_sync.webhooks import build_webhook_hook

app = create_app(
    job_hooks=[build_webhook_hook()],
    rate_limiter=build_rate_limiter(),
)
```

- **Webhooks (`alumni_sync.webhooks`)**: Sends a `POST` JSON payload (`event: "job.completed" | "job.failed"`, `job` summary) to `job.webhook_url` when a job finishes, retrying `429`, `5xx`, and transport errors up to `WEBHOOK_MAX_RETRIES` (default `3`, timeout `WEBHOOK_TIMEOUT_SECONDS=10`). When `WEBHOOK_SECRET` is set, requests include `X-Webhook-Timestamp` and `X-Webhook-Signature` (`t=<unix_ts>,v1=<hmac_sha256_hex>` signed over `<ts>.<body>`). Helpers `sign_webhook_payload` and `verify_webhook_signature` are exported for verification.
- **Rate Limiting (`alumni_sync.rate_limit`)**: Sliding-window per-key FastAPI dependency (`RATE_LIMIT_PER_MINUTE`, default `60`, window `RATE_LIMIT_WINDOW_SECONDS=60`; `0` disables). Emits `X-RateLimit-Limit`, `X-RateLimit-Remaining`, and `X-RateLimit-Reset` headers and returns `429` with `Retry-After` when exceeded.
- **Job Worker**: Runs inside the API process using SQLite (`JOBS_DB_PATH`, default `data/jobs.sqlite3`; `JOB_CONCURRENCY`, default `2`) and automatically resumes interrupted `running` jobs on restart.
