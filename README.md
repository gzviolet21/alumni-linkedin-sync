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
