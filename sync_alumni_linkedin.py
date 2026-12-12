"""CLI entry point (kept for backward compatibility).

Pure logic lives in `alumni_sync.core`, sheet/CSV I/O in `alumni_sync.adapters`.
This module holds the CLI, the synchronous search providers it still uses, and
the opt-in browser fallback. Names are re-exported so existing imports keep working.
"""

import argparse
import asyncio
import os
import random
import time
from typing import Any

import requests
from dotenv import load_dotenv

from alumni_sync.adapters.csv_file import CsvBatchWriter, load_csv_rows  # noqa: F401
from alumni_sync.adapters.layout import *  # noqa: F401,F403  (re-export column constants)
from alumni_sync.adapters.layout import (
    COL_ANGKATAN,
    COL_COMPANY,
    COL_INTERNSHIP_COMPANY,
    COL_LINKEDIN_URL,
    COL_LOCATION,
    COL_NAME,
    COL_NPM,
    COL_PRODI,
    COL_ROLE,
    COL_SOURCE,
    COL_STATUS,
    FIRST_DATA_ROW,
    cell,
    is_alumni_data_row,
    raw_cell,
    row_needs_fix,
    row_to_record,
)
from alumni_sync.adapters.sheets import SheetBatchWriter, connect_sheet, with_sheets_retry  # noqa: F401
from alumni_sync.config import env_float, env_int, env_str
from alumni_sync.core import matching as _matching
from alumni_sync.core.audit import audit_record, clean_fields
from alumni_sync.core.constants import *  # noqa: F401,F403  (re-export keyword lists)
from alumni_sync.core.constants import RETRYABLE_HTTP_STATUSES
from alumni_sync.core.extract import (  # noqa: F401
    _extract_metatag_description,
    _extract_metatags,
    _parse_linkedin_title,
    _parse_rich_extensions,
    _parse_structured_description,
    extract_profile_from_search_result,
    infer_employment_status,
    result_link,
    result_snippet,
    result_title,
)
from alumni_sync.core.matching import build_queries, score_candidate  # noqa: F401
from alumni_sync.core.models import Candidate
from alumni_sync.core.text import (  # noqa: F401
    _clean_field,
    _is_ex_role,
    _looks_like_education_only,
    _split_role_at_company,
    clean_linkedin_url,
    detect_url_name_mismatch,
    format_sheet_date,
    linkedin_slug,
    parse_sheet_date,
    tokenize_name,
)


class LinkedInCircuitBreakerError(RuntimeError):
    """Raised when LinkedIn redirects to a login wall, rate limit, or challenge."""


AUTHWALL_URL_MARKERS = (
    "/login",
    "/uas/login",
    "/authwall",
    "/checkpoint/",
    "/challenge/",
)


AUTHWALL_TEXT_MARKERS = (
    "security verification",
    "quick security check",
    "verify you are a human",
    "sign in to view",
    "join linkedin",
    "masuk ke linkedin",
)


_HTTP_SESSION: requests.Session | None = None


def _get_http_session() -> requests.Session:
    global _HTTP_SESSION
    if _HTTP_SESSION is None:
        _HTTP_SESSION = requests.Session()
    return _HTTP_SESSION


def _http_get_with_retry(
    url: str,
    *,
    params: dict[str, Any] | None = None,
    headers: dict[str, str] | None = None,
    timeout: int = 30,
    max_retries: int = 3,
) -> requests.Response:
    session = _get_http_session()
    attempt = 0
    while True:
        try:
            response = session.get(url, params=params, headers=headers, timeout=timeout)
            if response.status_code in RETRYABLE_HTTP_STATUSES and attempt < max_retries:
                wait = min(2.0 * (2**attempt), 30.0) + random.uniform(0.1, 0.5)
                print(
                    f"[Search HTTP {response.status_code}] Retrying {url} in {wait:.1f}s "
                    f"({attempt + 1}/{max_retries})..."
                )
                time.sleep(wait)
                attempt += 1
                continue
            return response
        except (requests.exceptions.ConnectionError, requests.exceptions.Timeout) as exc:
            if attempt >= max_retries:
                raise
            wait = min(2.0 * (2**attempt), 30.0) + random.uniform(0.1, 0.5)
            print(
                f"[Search network retry] {exc}; retrying in {wait:.1f}s "
                f"({attempt + 1}/{max_retries})..."
            )
            time.sleep(wait)
            attempt += 1


def search_serpapi(query: str) -> list[dict[str, Any]]:
    api_key = os.getenv("SERPAPI_API_KEY", "").strip()
    if not api_key:
        return []
    response = _http_get_with_retry(
        "https://serpapi.com/search.json",
        params={"engine": "google", "q": query, "api_key": api_key, "num": 5},
        timeout=30,
    )
    response.raise_for_status()
    return response.json().get("organic_results", [])


def search_google_cse(query: str) -> list[dict[str, Any]]:
    api_key = os.getenv("GOOGLE_SEARCH_API_KEY", "").strip()
    cx = os.getenv("GOOGLE_SEARCH_CX", "").strip()
    if not api_key or not cx:
        return []
    response = _http_get_with_retry(
        "https://www.googleapis.com/customsearch/v1",
        params={"q": query, "key": api_key, "cx": cx, "num": 5},
        timeout=30,
    )
    if response.status_code == 403:
        try:
            message = response.json()["error"]["message"]
        except Exception:
            message = response.text[:500]
        raise RuntimeError(
            "Google Custom Search returned 403 Forbidden. "
            "Check that the Custom Search API is enabled for this key, "
            "the API key restrictions allow customsearch.googleapis.com, "
            f"and GOOGLE_SEARCH_CX is correct. Google message: {message}"
        )
    response.raise_for_status()
    return response.json().get("items", [])


def search_bing(query: str) -> list[dict[str, Any]]:
    api_key = os.getenv("BING_SEARCH_API_KEY", "").strip()
    if not api_key:
        return []
    response = _http_get_with_retry(
        "https://api.bing.microsoft.com/v7.0/search",
        params={"q": query, "count": 5},
        headers={"Ocp-Apim-Subscription-Key": api_key},
        timeout=30,
    )
    response.raise_for_status()
    return response.json().get("webPages", {}).get("value", [])


def run_search_query(query: str) -> list[dict[str, Any]]:
    providers = [search_serpapi, search_google_cse, search_bing]
    for provider in providers:
        results = provider(query)
        if results:
            return results
    return []


def find_candidates(name: str, known_company: str, prodi: str = "") -> list[Candidate]:
    return _matching.find_candidates(name, known_company, prodi, search=run_search_query)


def clean_existing_row_fields(row: list[str]) -> tuple[dict[str, str], list[str]]:
    """Row wrapper over core.audit.clean_fields."""
    return clean_fields(
        cell(row, COL_STATUS),
        cell(row, COL_COMPANY),
        cell(row, COL_ROLE),
        cell(row, COL_LOCATION),
        raw_cell(row, COL_COMPANY),
    )


def lookup_profile_via_search(linkedin_url: str, name: str = "") -> dict[str, Any] | None:
    """Fetches indexed LinkedIn search result metadata for an existing profile URL without visiting LinkedIn."""
    slug = linkedin_slug(linkedin_url)
    if not slug:
        return None

    queries = [f"site:linkedin.com/in/{slug}"]
    if name:
        queries.append(f'site:linkedin.com/in "{slug}" "{name}"')
    else:
        queries.append(f'site:linkedin.com/in "{slug}"')

    target_url = clean_linkedin_url(linkedin_url).lower()
    for query in queries:
        results = run_search_query(query)
        for result in results:
            candidate_url = clean_linkedin_url(result_link(result)).lower()
            if candidate_url == target_url or f"/in/{slug.lower()}/" in candidate_url:
                return result
    return None


def is_authwall_or_challenge(current_url: str, page_title: str = "", body_snippet: str = "") -> bool:
    lowered_url = (current_url or "").lower()
    if any(marker in lowered_url for marker in AUTHWALL_URL_MARKERS):
        return True
    combined_text = f"{page_title} {body_snippet}".lower()
    return any(marker in combined_text for marker in AUTHWALL_TEXT_MARKERS)


class LinkedInBrowserSession:
    """Reuses a single Playwright browser session across rows and trips a circuit-breaker on authwalls."""

    def __init__(self, session_file: str, headless: bool = False) -> None:
        self.session_file = session_file
        self.headless = headless
        self._manager: Any = None
        self._browser: Any = None
        self.tripped_reason: str | None = None

    async def start(self) -> None:
        if self._browser is not None:
            return
        if not os.path.exists(self.session_file):
            raise LinkedInCircuitBreakerError(
                f"LinkedIn session file '{self.session_file}' not found. "
                "Run 'python create_linkedin_session.py' first or use '--mode search'."
            )
        from linkedin_scraper import BrowserManager

        self._manager = BrowserManager(headless=self.headless)
        self._browser = await self._manager.__aenter__()
        await self._browser.load_session(self.session_file)

    async def close(self) -> None:
        if self._manager is not None:
            try:
                await self._manager.__aexit__(None, None, None)
            finally:
                self._manager = None
                self._browser = None

    async def _check_page_health(self) -> None:
        page = self._browser.page
        current_url = page.url or ""
        try:
            title = await page.title()
        except Exception:
            title = ""
        if is_authwall_or_challenge(current_url, title):
            self.tripped_reason = (
                f"LinkedIn redirected to authwall/challenge ({current_url or title}). "
                "Stopping browser automation to protect your account."
            )
            raise LinkedInCircuitBreakerError(self.tripped_reason)

    async def scrape_profile(self, url: str) -> dict[str, str]:
        if self.tripped_reason:
            raise LinkedInCircuitBreakerError(self.tripped_reason)

        await self.start()
        from linkedin_scraper import PersonScraper

        page = self._browser.page
        scraper = PersonScraper(page)
        try:
            person = await scraper.scrape(url)
        except Exception as exc:
            await self._check_page_health()
            if is_authwall_or_challenge(str(exc)):
                self.tripped_reason = (
                    f"LinkedIn blocked or challenged browser session ({exc}). "
                    "Stopping browser automation to protect your account."
                )
                raise LinkedInCircuitBreakerError(self.tripped_reason) from exc
            raise

        await self._check_page_health()

        exp = person.experiences[0] if person.experiences else None
        return {
            "profile_name": person.name or "",
            "company": exp.institution_name if exp else "",
            "role": exp.position_title if exp else "",
            "location": (exp.location if exp else "") or person.location or "",
            "dates": f"{exp.from_date or ''} - {exp.to_date or ''}".strip(" -") if exp else "",
            "open_to_work": "Yes" if person.open_to_work else "No",
        }


def configured_search_providers() -> list[str]:
    providers = []
    if os.getenv("SERPAPI_API_KEY", "").strip():
        providers.append("SerpAPI")
    if os.getenv("GOOGLE_SEARCH_API_KEY", "").strip() and os.getenv("GOOGLE_SEARCH_CX", "").strip():
        providers.append("Google Custom Search")
    if os.getenv("BING_SEARCH_API_KEY", "").strip():
        providers.append("Bing Web Search")
    return providers


def candidates_summary(candidates: list[Candidate]) -> str:
    return " | ".join(f"{c.score}: {c.url}" for c in candidates[:3])


def _write_enriched_row(
    writer: SheetBatchWriter | CsvBatchWriter,
    row_number: int,
    row: list[str],
    *,
    extracted: dict[str, str],
    today: str,
    scrape_status: str,
    note: str,
    discovery_meta: tuple[str, int, str] | None,
) -> None:
    existing_company = cell(row, COL_COMPANY)
    existing_role = cell(row, COL_ROLE)
    existing_location = cell(row, COL_LOCATION)
    existing_status = cell(row, COL_STATUS)

    company = extracted.get("company") or existing_company
    role = extracted.get("role") or existing_role
    location = extracted.get("location") or existing_location
    status = extracted.get("status") or infer_employment_status(role, company, existing_status)

    if extracted.get("company") or extracted.get("role") or extracted.get("location") or extracted.get("status"):
        writer.queue(
            row_number,
            f"L{row_number}:T{row_number}",
            [[
                status,
                company,
                role,
                location,
                cell(row, 16),
                cell(row, 17),
                cell(row, 18),
                cell(row, COL_SOURCE) or "LinkedIn",
                today,
            ]],
        )

    if discovery_meta is not None:
        summary_str, best_score, match_status = discovery_meta
        writer.queue(
            row_number,
            f"U{row_number}:Z{row_number}",
            [[summary_str, best_score, match_status, scrape_status, today, note[:500]]],
        )
    else:
        writer.queue(
            row_number,
            f"X{row_number}:Z{row_number}",
            [[scrape_status, today, note[:500]]],
        )


def audit_and_clean_row(
    writer: SheetBatchWriter | CsvBatchWriter,
    row_number: int,
    row: list[str],
    today: str,
) -> tuple[str, str]:
    """Offline quality check + cleanup for an alumni row (zero external network calls)."""
    result = audit_record(row_to_record(row, row_number), raw_company=raw_cell(row, COL_COMPANY))
    cleaned = result.cleaned

    if result.status == "URL_MISMATCH":
        writer.queue(
            row_number,
            f"W{row_number}:Z{row_number}",
            [["URL_MISMATCH", "NEEDS_REVIEW", today, result.detail[:500]]],
        )
    elif result.status == "AUTO_CLEANED":
        writer.queue(
            row_number,
            f"L{row_number}:O{row_number}",
            [[cleaned["status"], cleaned["company"], cleaned["role"], cleaned["location"]]],
        )
        writer.queue(
            row_number,
            f"W{row_number}:Z{row_number}",
            [[
                "EXISTING_URL" if result.linkedin_url else "NO_URL",
                "CLEANED" if cleaned["company"] else "NEEDS_ENRICHMENT",
                today,
                result.detail[:500],
            ]],
        )
    elif result.status == "NEEDS_DISCOVERY":
        writer.queue(
            row_number,
            f"W{row_number}:Z{row_number}",
            [["MISSING_URL", "PENDING", today, "Needs LinkedIn URL discovery"]],
        )
    elif result.status == "NEEDS_ENRICHMENT":
        writer.queue(
            row_number,
            f"W{row_number}:Z{row_number}",
            [["EXISTING_URL", "PENDING", today, "Has LinkedIn URL; missing company or role"]],
        )
    return result.status, result.detail


async def process_row(
    writer: SheetBatchWriter | CsvBatchWriter,
    row_number: int,
    row: list[str],
    args: argparse.Namespace,
    threshold: int,
    mode: str,
    browser_session: LinkedInBrowserSession | None = None,
) -> str:
    name = cell(row, COL_NAME)
    prodi = cell(row, COL_PRODI)
    linkedin_url = clean_linkedin_url(cell(row, COL_LINKEDIN_URL))
    known_company = cell(row, COL_COMPANY) or cell(row, COL_INTERNSHIP_COMPANY)
    today = format_sheet_date()

    # Check if an existing URL clearly belongs to a different person before scraping it.
    if linkedin_url:
        mismatch = detect_url_name_mismatch(name, linkedin_url, cell(row, COL_ROLE))
        if mismatch:
            writer.queue(
                row_number,
                f"W{row_number}:Z{row_number}",
                [["URL_MISMATCH", "SKIPPED", today, mismatch[:500]]],
            )
            return "URL_MISMATCH"

    matched_candidate: Candidate | None = None
    discovery_meta: tuple[str, int, str] | None = None

    if not linkedin_url:
        candidates = find_candidates(name, known_company, prodi=prodi)
        if not candidates:
            writer.queue(
                row_number,
                f"W{row_number}:Z{row_number}",
                [["NO_CANDIDATE", "SKIPPED", today, "No LinkedIn candidate found"]],
            )
            return "NO_CANDIDATE"

        best = candidates[0]
        match_status = "MATCHED" if best.score >= threshold else "NEEDS_REVIEW"
        summary_str = candidates_summary(candidates)

        if match_status == "NEEDS_REVIEW":
            writer.queue(
                row_number,
                f"U{row_number}:Z{row_number}",
                [[summary_str, best.score, match_status, "PENDING", today, best.title[:400]]],
            )
            return "NEEDS_REVIEW"

        linkedin_url = best.url
        matched_candidate = best
        discovery_meta = (summary_str, best.score, match_status)
        writer.queue(row_number, f"H{row_number}:H{row_number}", [[linkedin_url]])

        if args.discover_only:
            writer.queue(
                row_number,
                f"U{row_number}:Z{row_number}",
                [[summary_str, best.score, match_status, "PENDING", today, best.title[:400]]],
            )
            return "DISCOVER_ONLY"
    elif args.discover_only:
        return "DISCOVER_ONLY"

    # 1. Search-First Enrichment (used in 'search' and 'hybrid' modes)
    search_extracted: dict[str, str] = {"profile_name": "", "company": "", "role": "", "location": ""}
    if mode in {"search", "hybrid"}:
        raw_result = (
            matched_candidate.raw_result
            if matched_candidate and matched_candidate.raw_result
            else lookup_profile_via_search(linkedin_url, name)
        )
        if raw_result:
            search_extracted = extract_profile_from_search_result(raw_result)

        has_job_signal = bool(search_extracted.get("company") or search_extracted.get("role"))
        if mode == "search" or has_job_signal:
            has_any_signal = has_job_signal or bool(search_extracted.get("location"))
            scrape_status = "OK" if has_job_signal else "PARTIAL"
            note = (
                f"Enriched via search metadata ({linkedin_url})"
                if has_any_signal
                else f"Matched URL; search snippet lacked role/company ({linkedin_url})"
            )
            _write_enriched_row(
                writer,
                row_number,
                row,
                extracted=search_extracted,
                today=today,
                scrape_status=scrape_status,
                note=note,
                discovery_meta=discovery_meta,
            )
            return "ENRICHED_SEARCH" if has_job_signal else "ENRICHED_PARTIAL"

    # 2. Opt-in Browser Fallback ('browser' mode, or 'hybrid' when search metadata had no role/company)
    if browser_session is None or browser_session.tripped_reason:
        _write_enriched_row(
            writer,
            row_number,
            row,
            extracted=search_extracted,
            today=today,
            scrape_status="PARTIAL",
            note=f"Browser session unavailable/paused; saved search metadata ({linkedin_url})",
            discovery_meta=discovery_meta,
        )
        return "ENRICHED_PARTIAL"

    try:
        scraped = await browser_session.scrape_profile(linkedin_url)
        merged = {
            "profile_name": scraped.get("profile_name") or search_extracted.get("profile_name", ""),
            "company": scraped.get("company") or search_extracted.get("company", ""),
            "role": scraped.get("role") or search_extracted.get("role", ""),
            "location": scraped.get("location") or search_extracted.get("location", ""),
        }
        _write_enriched_row(
            writer,
            row_number,
            row,
            extracted=merged,
            today=today,
            scrape_status="OK",
            note=f"Scraped via browser ({linkedin_url})",
            discovery_meta=discovery_meta,
        )
        return "SCRAPED_BROWSER"
    except LinkedInCircuitBreakerError as exc:
        print(f"WARNING: {exc}")
        _write_enriched_row(
            writer,
            row_number,
            row,
            extracted=search_extracted,
            today=today,
            scrape_status="BLOCKED_AUTHWALL",
            note=str(exc)[:500],
            discovery_meta=discovery_meta,
        )
        return "BLOCKED_AUTHWALL"
    except Exception as exc:
        _write_enriched_row(
            writer,
            row_number,
            row,
            extracted=search_extracted,
            today=today,
            scrape_status="ERROR",
            note=str(exc)[:500],
            discovery_meta=discovery_meta,
        )
        return "SCRAPE_ERROR"


def build_arg_parser() -> argparse.ArgumentParser:
    default_mode = env_str("ENRICHMENT_MODE", "search").lower()
    if default_mode not in {"search", "hybrid", "browser"}:
        default_mode = "search"

    parser = argparse.ArgumentParser(
        description="Sync alumni career data (Google Sheets or local CSV) using Search API metadata and offline quality checks."
    )
    parser.add_argument(
        "--csv",
        default="",
        help="Path to a local CSV export of the alumni sheet (bypasses Google Sheets API).",
    )
    parser.add_argument(
        "--output",
        default="",
        help="Output CSV path when using --csv (defaults to '<input>_synced.csv').",
    )
    parser.add_argument(
        "--audit-only",
        action="store_true",
        help="Offline quality audit & headline/'nan' cleanup with zero Search API or LinkedIn calls.",
    )
    parser.add_argument(
        "--mode",
        choices=["search", "hybrid", "browser"],
        default=default_mode,
        help=(
            "Enrichment strategy: 'search' (default, zero LinkedIn browser automation), "
            "'hybrid' (search metadata first, Playwright fallback when snippet lacks role/company), "
            "or 'browser' (always scrape with Playwright session)."
        ),
    )
    parser.add_argument(
        "--discover-only",
        action="store_true",
        help="Only search and score LinkedIn URLs without enriching job fields.",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Print planned updates without writing to Google Sheets or output CSV.",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="Re-process all valid alumni rows regardless of freshness or terminal status.",
    )
    parser.add_argument(
        "--retry-incomplete",
        action="store_true",
        help="Re-process rows previously marked PARTIAL, ERROR, PENDING, or BLOCKED_AUTHWALL.",
    )
    parser.add_argument(
        "--limit",
        type=int,
        default=0,
        help="Maximum number of rows to process in this run (0 = no limit).",
    )
    parser.add_argument(
        "--batch-size",
        type=int,
        default=env_int("SHEETS_BATCH_SIZE", 10),
        help="Number of processed rows to buffer before flushing a Google Sheets batch_update.",
    )
    return parser


def run_offline_audit(rows: list[list[str]], writer: SheetBatchWriter | CsvBatchWriter) -> None:
    today = format_sheet_date()
    scanned = 0
    counts: dict[str, int] = {}
    by_angkatan: dict[str, dict[str, int]] = {}
    seen_npms: dict[str, int] = {}
    duplicates: list[tuple[int, str, str]] = []
    mismatches: list[tuple[int, str, str, str]] = []
    cleaned_rows: list[tuple[int, str, str]] = []

    for row_number, row in enumerate(rows, start=1):
        if row_number < FIRST_DATA_ROW or not is_alumni_data_row(row):
            continue
        scanned += 1
        npm = cell(row, COL_NPM)
        name = cell(row, COL_NAME)
        angkatan = cell(row, COL_ANGKATAN) or "Unknown"

        if npm in seen_npms:
            duplicates.append((row_number, npm, name))
        else:
            seen_npms[npm] = row_number

        status, detail = audit_and_clean_row(writer, row_number, row, today)
        counts[status] = counts.get(status, 0) + 1
        by_angkatan.setdefault(angkatan, {})
        by_angkatan[angkatan][status] = by_angkatan[angkatan].get(status, 0) + 1

        if status == "URL_MISMATCH":
            mismatches.append((row_number, name, cell(row, COL_LINKEDIN_URL), detail))
        elif status == "AUTO_CLEANED":
            cleaned_rows.append((row_number, name, detail))

    writer.flush()

    print("=== Offline Alumni Sheet Audit Summary ===")
    print(f"Total alumni rows scanned: {scanned}")
    for key, val in sorted(counts.items()):
        print(f"  {key}: {val}")

    print("\nBy Angkatan:")
    for angkatan, sub in sorted(by_angkatan.items()):
        summary = ", ".join(f"{k}={v}" for k, v in sorted(sub.items()))
        print(f"  {angkatan}: {summary}")

    if duplicates:
        print(f"\nDuplicate NPM rows ({len(duplicates)}):")
        for rnum, npm, name in duplicates:
            print(f"  Row {rnum}: NPM={npm} ({name})")

    if mismatches:
        print(f"\nFlagged URL/Profile Mismatches ({len(mismatches)}):")
        for rnum, name, url, reason in mismatches:
            print(f"  Row {rnum}: {name} -> {url} [{reason}]")

    if cleaned_rows:
        print(f"\nAuto-Cleaned Rows ({len(cleaned_rows)}):")
        for rnum, name, detail in cleaned_rows:
            print(f"  Row {rnum}: {name} [{detail}]")


async def main(args: argparse.Namespace | None = None) -> None:
    load_dotenv()
    if args is None:
        args = build_arg_parser().parse_args()

    if args.csv:
        rows = load_csv_rows(args.csv)
        base, ext = os.path.splitext(args.csv)
        output_path = args.output or f"{base}_synced{ext or '.csv'}"
        writer: SheetBatchWriter | CsvBatchWriter = CsvBatchWriter(
            rows, output_path, dry_run=args.dry_run
        )
    else:
        ws = connect_sheet()
        rows = with_sheets_retry(ws.get_all_values, description="fetch all worksheet rows")
        writer = SheetBatchWriter(ws, dry_run=args.dry_run, batch_rows=args.batch_size)

    if args.audit_only:
        run_offline_audit(rows, writer)
        if args.csv and not args.dry_run:
            print(f"\nSaved cleaned CSV to: {writer.output_path}")
        return

    threshold = env_int("MATCH_THRESHOLD", 72)
    stale_after_days = env_int("ONLY_STALE_AFTER_DAYS", 60)
    default_delay = 1.5 if args.mode == "search" else 6.0
    delay = env_float("REQUEST_DELAY_SECONDS", default_delay)
    jitter = env_float("REQUEST_JITTER_SECONDS", 1.5 if args.mode != "search" else 0.3)

    providers = configured_search_providers()
    if not providers and (args.mode in {"search", "hybrid"} or args.discover_only):
        raise RuntimeError(
            "No search provider is fully configured. Add SERPAPI_API_KEY, "
            "or both GOOGLE_SEARCH_API_KEY and GOOGLE_SEARCH_CX, "
            "or BING_SEARCH_API_KEY to .env."
        )
    if providers:
        print(f"Using search provider(s): {', '.join(providers)} | mode={args.mode}")
    else:
        print(f"Running without search provider | mode={args.mode}")

    session_file = env_str("LINKEDIN_SESSION_FILE", "session.json")
    headless = env_str("BROWSER_HEADLESS", "false").lower() in {"1", "true", "yes"}
    browser_session = (
        LinkedInBrowserSession(session_file=session_file, headless=headless)
        if args.mode in {"hybrid", "browser"} and not args.discover_only
        else None
    )

    scanned = 0
    processed = 0
    skipped_clean = 0
    results: dict[str, int] = {}

    try:
        for row_number, row in enumerate(rows, start=1):
            if row_number < FIRST_DATA_ROW or not is_alumni_data_row(row):
                continue
            scanned += 1
            if not args.force and not row_needs_fix(
                row, stale_after_days, retry_incomplete=args.retry_incomplete
            ):
                skipped_clean += 1
                continue

            if args.mode == "browser" and browser_session and browser_session.tripped_reason:
                print("Circuit-breaker active in browser-only mode; stopping run early.")
                break

            print(f"Processing row {row_number}: {cell(row, COL_NAME)}")
            result = await process_row(
                writer=writer,
                row_number=row_number,
                row=row,
                args=args,
                threshold=threshold,
                mode=args.mode,
                browser_session=browser_session,
            )
            results[result] = results.get(result, 0) + 1
            processed += 1
            writer.maybe_flush()

            if args.limit and processed >= args.limit:
                break

            sleep_seconds = max(0.0, delay + random.uniform(0.0, max(0.0, jitter)))
            if sleep_seconds > 0:
                await asyncio.sleep(sleep_seconds)
    finally:
        writer.flush()
        if browser_session is not None:
            await browser_session.close()

    print("Done.")
    print(f"Scanned alumni rows: {scanned}")
    print(f"Skipped fresh/clean rows: {skipped_clean}")
    print(f"Processed rows: {processed}")
    if not args.dry_run:
        if isinstance(writer, CsvBatchWriter):
            print(f"Saved updated CSV to: {writer.output_path}")
        else:
            print(
                f"Google Sheets batch flushes: {writer.total_flushes} "
                f"({writer.total_ranges_written} range updates)"
            )
    for result, count in sorted(results.items()):
        print(f"{result}: {count}")


if __name__ == "__main__":
    load_dotenv()
    cli_args = build_arg_parser().parse_args()
    if cli_args.audit_only:
        if cli_args.csv:
            csv_rows = load_csv_rows(cli_args.csv)
            base_name, file_ext = os.path.splitext(cli_args.csv)
            out_path = cli_args.output or f"{base_name}_synced{file_ext or '.csv'}"
            csv_writer = CsvBatchWriter(csv_rows, out_path, dry_run=cli_args.dry_run)
            run_offline_audit(csv_rows, csv_writer)
            if not cli_args.dry_run:
                print(f"\nSaved cleaned CSV to: {out_path}")
        else:
            asyncio.run(main(cli_args))
    else:
        asyncio.run(main(cli_args))
