import argparse
import asyncio
import os
import re
import time
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Any
from urllib.parse import urlsplit, urlunsplit

import gspread
import requests
from dotenv import load_dotenv


HEADER_ROW = 3
FIRST_DATA_ROW = 5

COL_NPM = 2
COL_NAME = 3
COL_LINKEDIN_URL = 8
COL_INTERNSHIP_COMPANY = 9
COL_STATUS = 12
COL_COMPANY = 13
COL_ROLE = 14
COL_LOCATION = 15
COL_SOURCE = 19
COL_UPDATED_AT = 20
COL_CANDIDATES = 21
COL_CONFIDENCE = 22
COL_MATCH_STATUS = 23
COL_SCRAPE_STATUS = 24
COL_LAST_CHECKED = 25
COL_NOTES = 26


@dataclass
class Candidate:
    url: str
    title: str
    snippet: str
    score: int


def env_int(name: str, default: int) -> int:
    value = os.getenv(name, "").strip()
    return int(value) if value else default


def env_float(name: str, default: float) -> float:
    value = os.getenv(name, "").strip()
    return float(value) if value else default


def cell(row: list[str], column: int) -> str:
    idx = column - 1
    return row[idx].strip() if idx < len(row) else ""


def clean_linkedin_url(url: str) -> str:
    if not url:
        return ""
    parts = urlsplit(url.strip())
    if "linkedin.com/in/" not in parts.netloc + parts.path:
        return url.strip()
    path = parts.path.rstrip("/") + "/"
    return urlunsplit((parts.scheme or "https", parts.netloc, path, "", ""))


def is_alumni_data_row(row: list[str]) -> bool:
    return bool(cell(row, COL_NPM) and cell(row, COL_NAME))


def parse_sheet_date(value: str) -> datetime | None:
    for fmt in ("%Y-%m-%d", "%d/%m/%Y", "%m/%d/%Y"):
        try:
            return datetime.strptime(value, fmt)
        except ValueError:
            pass
    return None


def row_needs_fix(row: list[str], stale_after_days: int) -> bool:
    linkedin_url = cell(row, COL_LINKEDIN_URL)
    company = cell(row, COL_COMPANY)
    role = cell(row, COL_ROLE)
    match_status = cell(row, COL_MATCH_STATUS).upper()
    scrape_status = cell(row, COL_SCRAPE_STATUS).upper()
    last_checked = parse_sheet_date(cell(row, COL_LAST_CHECKED))

    stale = True
    if last_checked:
        stale = last_checked < datetime.now() - timedelta(days=stale_after_days)

    if stale:
        return True

    # Fresh terminal states should not be retried every run. Use --force to retry them.
    if match_status in {"NO_CANDIDATE", "NEEDS_REVIEW", "LOW_CONFIDENCE"}:
        return False
    if scrape_status in {"OK", "ERROR", "SKIPPED"}:
        return False

    return not linkedin_url or not company or not role


def build_queries(name: str, known_company: str) -> list[str]:
    queries = []
    if known_company:
        queries.append(f'site:linkedin.com/in "{name}" "{known_company}"')
    queries.extend(
        [
            f'site:linkedin.com/in "{name}" "Universitas Indonesia"',
            f'site:linkedin.com/in "{name}" "Teknik Kimia"',
            f'site:linkedin.com/in "{name}" "DTK UI"',
        ]
    )
    return queries


def tokenize_name(name: str) -> list[str]:
    return [part for part in re.split(r"\s+", name.lower()) if len(part) > 1]


def score_candidate(name: str, title: str, snippet: str, known_company: str) -> int:
    text = f"{title} {snippet}".lower()
    name_parts = tokenize_name(name)
    if not name_parts:
        return 0

    score = 0
    matched = sum(1 for part in name_parts if part in text)
    score += int((matched / len(name_parts)) * 55)

    if "linkedin.com/in/" in text:
        score += 10
    if "universitas indonesia" in text:
        score += 15
    if "teknik kimia" in text or "chemical engineering" in text:
        score += 10
    if known_company and known_company.lower() in text:
        score += 10

    return min(score, 100)


def search_serpapi(query: str) -> list[dict[str, Any]]:
    api_key = os.getenv("SERPAPI_API_KEY", "").strip()
    if not api_key:
        return []
    response = requests.get(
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
    response = requests.get(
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
    response = requests.get(
        "https://api.bing.microsoft.com/v7.0/search",
        params={"q": query, "count": 5},
        headers={"Ocp-Apim-Subscription-Key": api_key},
        timeout=30,
    )
    response.raise_for_status()
    return response.json().get("webPages", {}).get("value", [])


def result_link(result: dict[str, Any]) -> str:
    return result.get("link") or result.get("url") or ""


def result_title(result: dict[str, Any]) -> str:
    return result.get("title") or result.get("name") or ""


def result_snippet(result: dict[str, Any]) -> str:
    return result.get("snippet") or ""


def find_candidates(name: str, known_company: str) -> list[Candidate]:
    candidates: dict[str, Candidate] = {}
    providers = [search_serpapi, search_google_cse, search_bing]

    for query in build_queries(name, known_company):
        for provider in providers:
            results = provider(query)
            if results:
                break
        else:
            results = []

        for result in results:
            url = clean_linkedin_url(result_link(result))
            if "linkedin.com/in/" not in url:
                continue
            title = result_title(result)
            snippet = result_snippet(result)
            score = score_candidate(name, f"{title} {url}", snippet, known_company)
            existing = candidates.get(url)
            if not existing or score > existing.score:
                candidates[url] = Candidate(url, title, snippet, score)

    return sorted(candidates.values(), key=lambda c: c.score, reverse=True)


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


def worksheet_update(ws: Any, range_name: str, values: list[list[Any]], dry_run: bool) -> None:
    if dry_run:
        print(f"DRY RUN update {range_name}: {values}")
        return
    ws.update(values, range_name=range_name)


def connect_sheet() -> Any:
    service_account_file = os.getenv("GOOGLE_SERVICE_ACCOUNT_FILE", "service_account.json")
    spreadsheet_id = os.getenv("SPREADSHEET_ID", "")
    sheet_name = os.getenv("SHEET_NAME", "DATABASE")
    if not spreadsheet_id:
        raise RuntimeError("SPREADSHEET_ID is required.")
    gc = gspread.service_account(filename=service_account_file)
    return gc.open_by_key(spreadsheet_id).worksheet(sheet_name)


async def scrape_profile(url: str) -> dict[str, str]:
    from linkedin_scraper import BrowserManager, PersonScraper

    session_file = os.getenv("LINKEDIN_SESSION_FILE", "session.json")
    async with BrowserManager(headless=False) as browser:
        await browser.load_session(session_file)
        scraper = PersonScraper(browser.page)
        person = await scraper.scrape(url)

    exp = person.experiences[0] if person.experiences else None
    return {
        "profile_name": person.name or "",
        "company": exp.institution_name if exp else "",
        "role": exp.position_title if exp else "",
        "location": (exp.location if exp else "") or person.location or "",
        "dates": f"{exp.from_date or ''} - {exp.to_date or ''}".strip(" -") if exp else "",
        "open_to_work": "Yes" if person.open_to_work else "No",
    }


async def process_row(
    ws: Any,
    row_number: int,
    row: list[str],
    args: argparse.Namespace,
    threshold: int,
) -> str:
    name = cell(row, COL_NAME)
    linkedin_url = clean_linkedin_url(cell(row, COL_LINKEDIN_URL))
    known_company = cell(row, COL_COMPANY) or cell(row, COL_INTERNSHIP_COMPANY)
    today = str(date.today())

    if not linkedin_url:
        candidates = find_candidates(name, known_company)
        if not candidates:
            worksheet_update(
                ws,
                f"W{row_number}:Z{row_number}",
                [["NO_CANDIDATE", "SKIPPED", today, "No LinkedIn candidate found"]],
                args.dry_run,
            )
            return "NO_CANDIDATE"

        best = candidates[0]
        status = "MATCHED" if best.score >= threshold else "NEEDS_REVIEW"
        worksheet_update(
            ws,
            f"H{row_number}:H{row_number}",
            [[best.url if best.score >= threshold else ""]],
            args.dry_run,
        )
        worksheet_update(
            ws,
            f"U{row_number}:Z{row_number}",
            [[candidates_summary(candidates), best.score, status, "PENDING", today, best.title[:400]]],
            args.dry_run,
        )
        linkedin_url = best.url if best.score >= threshold else ""

        if status == "NEEDS_REVIEW":
            return "NEEDS_REVIEW"

    if args.discover_only or not linkedin_url:
        return "DISCOVER_ONLY"

    try:
        scraped = await scrape_profile(linkedin_url)
        company = scraped["company"] or cell(row, COL_COMPANY)
        role = scraped["role"] or cell(row, COL_ROLE)
        location = scraped["location"] or cell(row, COL_LOCATION)
        status = "Kerja" if company or role else cell(row, COL_STATUS) or "Belum Diketahui"

        worksheet_update(
            ws,
            f"L{row_number}:T{row_number}",
            [[
                status,
                company,
                role,
                location,
                cell(row, 16),
                cell(row, 17),
                cell(row, 18),
                "LinkedIn",
                today,
            ]],
            args.dry_run,
        )
        worksheet_update(
            ws,
            f"X{row_number}:Z{row_number}",
            [["OK", today, f"Scraped {linkedin_url}"]],
            args.dry_run,
        )
        return "SCRAPED_OK"
    except Exception as exc:
        worksheet_update(
            ws,
            f"X{row_number}:Z{row_number}",
            [["ERROR", today, str(exc)[:500]]],
            args.dry_run,
        )
        return "SCRAPE_ERROR"


async def main() -> None:
    load_dotenv()

    parser = argparse.ArgumentParser()
    parser.add_argument("--discover-only", action="store_true")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--force", action="store_true")
    parser.add_argument("--limit", type=int, default=0)
    args = parser.parse_args()

    threshold = env_int("MATCH_THRESHOLD", 72)
    stale_after_days = env_int("ONLY_STALE_AFTER_DAYS", 60)
    delay = env_float("REQUEST_DELAY_SECONDS", 6)

    providers = configured_search_providers()
    if not providers:
        raise RuntimeError(
            "No search provider is fully configured. Add SERPAPI_API_KEY, "
            "or both GOOGLE_SEARCH_API_KEY and GOOGLE_SEARCH_CX, "
            "or BING_SEARCH_API_KEY to .env."
        )
    print(f"Using search provider(s): {', '.join(providers)}")

    ws = connect_sheet()
    rows = ws.get_all_values()

    scanned = 0
    processed = 0
    skipped_clean = 0
    results: dict[str, int] = {}
    for row_number, row in enumerate(rows, start=1):
        if row_number < FIRST_DATA_ROW or not is_alumni_data_row(row):
            continue
        scanned += 1
        if not args.force and not row_needs_fix(row, stale_after_days):
            skipped_clean += 1
            continue

        print(f"Processing row {row_number}: {cell(row, COL_NAME)}")
        result = await process_row(ws, row_number, row, args, threshold)
        results[result] = results.get(result, 0) + 1
        processed += 1

        if args.limit and processed >= args.limit:
            break
        time.sleep(delay)

    print("Done.")
    print(f"Scanned alumni rows: {scanned}")
    print(f"Skipped fresh/clean rows: {skipped_clean}")
    print(f"Processed rows: {processed}")
    for result, count in sorted(results.items()):
        print(f"{result}: {count}")


if __name__ == "__main__":
    asyncio.run(main())
