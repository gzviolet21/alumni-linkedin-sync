import argparse
import asyncio
import csv
import os
import random
import re
import time
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from typing import Any, Callable, TypeVar
from urllib.parse import urlsplit, urlunsplit

import gspread
from gspread.exceptions import APIError as GSpreadAPIError
import requests
from dotenv import load_dotenv


HEADER_ROW = 3
FIRST_DATA_ROW = 5

COL_NO = 1
COL_NPM = 2
COL_NAME = 3
COL_ANGKATAN = 4
COL_PRODI = 5
COL_IPK = 6
COL_RG = 7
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

AUTO_REVIEW_HEADERS = [
    "LinkedIn Candidates",
    "Match Confidence",
    "Match Status",
    "Enrichment Status",
    "Last Checked",
    "Automation Notes",
]

PLACEHOLDER_VALUES = {"nan", "none", "null", "n/a", "-", "--"}
RETRYABLE_HTTP_STATUSES = {429, 500, 502, 503, 504}
TERMINAL_MATCH_STATUSES = {"NO_CANDIDATE", "NEEDS_REVIEW", "LOW_CONFIDENCE", "URL_MISMATCH"}
TERMINAL_SCRAPE_STATUSES = {"OK", "PARTIAL", "ERROR", "SKIPPED", "BLOCKED_AUTHWALL"}

EDUCATION_KEYWORDS = (
    "universitas indonesia",
    "university of indonesia",
    "university of infonesia",
    "university",
    "universitas",
    "institut teknologi",
    "sekolah tinggi",
    "politeknik",
    "faculty of",
    "fakultas",
    "departemen teknik",
    "bioprocess engineering",
    "chemical engineering",
    "fresh graduate",
    "freshgraduate",
    "undergraduate",
)
GRADUATE_STUDY_KEYWORDS = (
    "master student",
    "master's student",
    "msc ",
    "ms student",
    "graduate student",
    "doctoral",
    "phd",
    "ph.d",
    "mahasiswa magister",
    "mahasiswa s2",
    "mahasiswa s3",
    "postgraduate",
    "(s2)",
    "(s3)",
)
ACADEMIC_STAFF_KEYWORDS = (
    "lecturer",
    "dosen",
    "professor",
    "research assistant",
    "teaching assistant",
    "researcher",
    "peneliti",
    "postdoctoral",
)
WRONG_MAJOR_KEYWORDS = (
    "computer science student",
    "broadcasting communication",
    "global telecommunications & technology leader",
)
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

T = TypeVar("T")


class LinkedInCircuitBreakerError(RuntimeError):
    """Raised when LinkedIn redirects to a login wall, rate limit, or challenge."""


@dataclass
class Candidate:
    url: str
    title: str
    snippet: str
    score: int
    raw_result: dict[str, Any] = field(default_factory=dict)


def env_int(name: str, default: int) -> int:
    value = os.getenv(name, "").strip()
    return int(value) if value else default


def env_float(name: str, default: float) -> float:
    value = os.getenv(name, "").strip()
    return float(value) if value else default


def env_str(name: str, default: str) -> str:
    value = os.getenv(name, "").strip()
    return value if value else default


def raw_cell(row: list[str], column: int) -> str:
    idx = column - 1
    return row[idx].strip() if idx < len(row) else ""


def cell(row: list[str], column: int) -> str:
    value = raw_cell(row, column)
    if value.lower() in PLACEHOLDER_VALUES:
        return ""
    return value


def clean_linkedin_url(url: str) -> str:
    if not url:
        return ""
    raw = url.strip()
    if "://" not in raw and raw.startswith(("www.linkedin.com/", "linkedin.com/", "id.linkedin.com/")):
        raw = "https://" + raw
    parts = urlsplit(raw)
    combined = (parts.netloc + parts.path).lower()
    if "linkedin.com/in/" not in combined:
        return raw
    netloc = "www.linkedin.com" if parts.netloc.lower().endswith("linkedin.com") else parts.netloc
    slug_match = re.search(r"(/in/[^/?#]+)", parts.path)
    path = (slug_match.group(1) if slug_match else parts.path.rstrip("/")) + "/"
    return urlunsplit(("https", netloc, path, "", ""))


def linkedin_slug(url: str) -> str:
    cleaned = clean_linkedin_url(url)
    match = re.search(r"linkedin\.com/in/([^/?#]+)", cleaned, flags=re.IGNORECASE)
    return match.group(1) if match else ""


def is_alumni_data_row(row: list[str]) -> bool:
    npm = cell(row, COL_NPM)
    name = cell(row, COL_NAME)
    return bool(npm and npm.isdigit() and name)


def parse_sheet_date(value: str) -> datetime | None:
    for fmt in ("%d/%m/%Y", "%Y-%m-%d", "%m/%d/%Y"):
        try:
            return datetime.strptime(value, fmt)
        except ValueError:
            pass
    return None


def format_sheet_date(d: date | None = None) -> str:
    return (d or date.today()).strftime("%d/%m/%Y")


def tokenize_name(name: str) -> list[str]:
    cleaned = re.sub(r"[^a-z0-9\s]", " ", name.lower())
    return [part for part in cleaned.split() if len(part) > 1]


def detect_url_name_mismatch(name: str, linkedin_url: str, headline: str = "") -> str | None:
    """Returns a reason string if the LinkedIn URL slug or headline clearly belongs to another person."""
    slug = linkedin_slug(linkedin_url).lower()
    if not slug:
        return None

    # Strip LinkedIn's trailing random hex/numeric suffix (e.g. -80a3ab176)
    slug_core = re.sub(r"-[0-9a-f]{6,}$", "", slug)
    slug_alnum = re.sub(r"[^a-z0-9]", "", slug_core)
    name_parts = [p for p in tokenize_name(name) if p not in {"muhammad", "muhamad", "putri", "putra", "br", "bin"}]
    if not name_parts:
        name_parts = tokenize_name(name)

    matched = False
    for part in name_parts:
        if len(part) >= 3 and part in slug_alnum:
            matched = True
            break
        if len(part) >= 4 and part[:4] in slug_alnum:
            matched = True
            break

    # Also allow concatenated initials + first/last name (e.g., "mdaffabryantp" or "syahlazn" or "varrelar")
    if not matched and len(slug_alnum) >= 4:
        all_parts = tokenize_name(name)
        for part in all_parts:
            if len(part) >= 4 and part[:4] in slug_alnum:
                matched = True
                break

    if not matched:
        return f"URL slug '{slug_core}' has no overlap with name '{name}'"

    headline_lower = (headline or "").lower()
    for bad_marker in WRONG_MAJOR_KEYWORDS:
        if bad_marker in headline_lower:
            return f"Headline contains likely non-DTK profile marker ('{bad_marker}')"

    return None


def row_needs_fix(
    row: list[str],
    stale_after_days: int,
    retry_incomplete: bool = False,
) -> bool:
    linkedin_url = cell(row, COL_LINKEDIN_URL)
    company = cell(row, COL_COMPANY)
    role = cell(row, COL_ROLE)
    match_status = cell(row, COL_MATCH_STATUS).upper()
    scrape_status = cell(row, COL_SCRAPE_STATUS).upper()
    last_checked = parse_sheet_date(cell(row, COL_LAST_CHECKED) or cell(row, COL_UPDATED_AT))

    if retry_incomplete and scrape_status in {"PARTIAL", "ERROR", "BLOCKED_AUTHWALL", "PENDING"}:
        return True

    if raw_cell(row, COL_COMPANY).lower() in PLACEHOLDER_VALUES:
        return True

    stale = True
    if last_checked:
        stale = last_checked < datetime.now() - timedelta(days=stale_after_days)

    if stale:
        return True

    if match_status in TERMINAL_MATCH_STATUSES:
        return False
    if scrape_status in TERMINAL_SCRAPE_STATUSES:
        return False

    return not linkedin_url or not company or not role


# ---------------------------------------------------------------------------
# Retry & Batched Writers (Google Sheets + Local CSV)
# ---------------------------------------------------------------------------


def _gspread_status_code(exc: GSpreadAPIError) -> int | None:
    response = getattr(exc, "response", None)
    status = getattr(response, "status_code", None)
    if isinstance(status, int):
        return status
    code = getattr(exc, "code", None)
    return code if isinstance(code, int) else None


def with_sheets_retry(
    operation: Callable[[], T],
    *,
    description: str = "Google Sheets request",
    max_retries: int | None = None,
    initial_backoff: float | None = None,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> T:
    retries = env_int("SHEETS_MAX_RETRIES", 5) if max_retries is None else max_retries
    base_delay = (
        env_float("SHEETS_INITIAL_BACKOFF_SECONDS", 2.0)
        if initial_backoff is None
        else initial_backoff
    )

    attempt = 0
    while True:
        try:
            return operation()
        except GSpreadAPIError as exc:
            status = _gspread_status_code(exc)
            if status not in RETRYABLE_HTTP_STATUSES or attempt >= retries:
                raise
            wait = min(base_delay * (2**attempt), 60.0) + random.uniform(0.1, 0.8)
            print(
                f"[Sheets retry {attempt + 1}/{retries}] {description} hit HTTP {status}; "
                f"backing off {wait:.1f}s..."
            )
            sleep_fn(wait)
            attempt += 1
        except (requests.exceptions.ConnectionError, requests.exceptions.Timeout) as exc:
            if attempt >= retries:
                raise
            wait = min(base_delay * (2**attempt), 60.0) + random.uniform(0.1, 0.8)
            print(
                f"[Sheets retry {attempt + 1}/{retries}] {description} network error ({exc}); "
                f"backing off {wait:.1f}s..."
            )
            sleep_fn(wait)
            attempt += 1


class SheetBatchWriter:
    """Buffers A1 range updates and commits them via a single Sheets batchUpdate call."""

    def __init__(
        self,
        ws: Any,
        *,
        dry_run: bool = False,
        batch_rows: int = 10,
        max_retries: int | None = None,
        initial_backoff: float | None = None,
        sleep_fn: Callable[[float], None] = time.sleep,
    ) -> None:
        self.ws = ws
        self.dry_run = dry_run
        self.batch_rows = max(1, batch_rows)
        self.max_retries = max_retries
        self.initial_backoff = initial_backoff
        self.sleep_fn = sleep_fn
        self._pending: list[dict[str, Any]] = []
        self._queued_rows: set[int] = set()
        self.total_flushes = 0
        self.total_ranges_written = 0

    def queue(self, row_number: int, range_name: str, values: list[list[Any]]) -> None:
        if self.dry_run:
            print(f"DRY RUN update {range_name}: {values}")
            return
        self._pending.append({"range": range_name, "values": values})
        self._queued_rows.add(row_number)

    def maybe_flush(self) -> None:
        if not self.dry_run and len(self._queued_rows) >= self.batch_rows:
            self.flush()

    def flush(self) -> None:
        if self.dry_run or not self._pending:
            return
        payload = list(self._pending)
        row_count = len(self._queued_rows)
        with_sheets_retry(
            lambda: self.ws.batch_update(payload, value_input_option="RAW"),
            description=f"batch_update ({len(payload)} ranges across {row_count} rows)",
            max_retries=self.max_retries,
            initial_backoff=self.initial_backoff,
            sleep_fn=self.sleep_fn,
        )
        self.total_flushes += 1
        self.total_ranges_written += len(payload)
        self._pending.clear()
        self._queued_rows.clear()


def _col_letters_to_index(letters: str) -> int:
    idx = 0
    for ch in letters.upper():
        idx = idx * 26 + (ord(ch) - ord("A") + 1)
    return idx


class CsvBatchWriter:
    """Applies A1 range updates in memory to a CSV table and saves to output_path on flush()."""

    def __init__(self, rows: list[list[str]], output_path: str, *, dry_run: bool = False) -> None:
        self.rows = [list(r) for r in rows]
        self.output_path = output_path
        self.dry_run = dry_run
        self.total_flushes = 0
        self.total_ranges_written = 0

        # Ensure header row (row 3) has U:Z labels if extending a 20-column export.
        if len(self.rows) >= HEADER_ROW:
            header = self.rows[HEADER_ROW - 1]
            if len(header) < COL_NOTES:
                header.extend([""] * (COL_NOTES - len(header)))
            for offset, label in enumerate(AUTO_REVIEW_HEADERS):
                col_idx = COL_CANDIDATES - 1 + offset
                if not header[col_idx].strip():
                    header[col_idx] = label

    def queue(self, row_number: int, range_name: str, values: list[list[Any]]) -> None:
        if self.dry_run:
            print(f"DRY RUN update {range_name}: {values}")
            return
        match = re.match(r"^([A-Z]+)(\d+)(?::([A-Z]+)(\d+))?$", range_name.upper())
        if not match:
            raise ValueError(f"Unsupported A1 range: {range_name}")
        start_col = _col_letters_to_index(match.group(1))
        start_row = int(match.group(2))
        for r_offset, row_vals in enumerate(values):
            target_row_idx = start_row - 1 + r_offset
            while len(self.rows) <= target_row_idx:
                self.rows.append([])
            target_row = self.rows[target_row_idx]
            needed_len = start_col - 1 + len(row_vals)
            if len(target_row) < needed_len:
                target_row.extend([""] * (needed_len - len(target_row)))
            for c_offset, val in enumerate(row_vals):
                target_row[start_col - 1 + c_offset] = "" if val is None else str(val)
        self.total_ranges_written += 1

    def maybe_flush(self) -> None:
        pass

    def flush(self) -> None:
        if self.dry_run:
            return
        parent = os.path.dirname(self.output_path)
        if parent:
            os.makedirs(parent, exist_ok=True)
        with open(self.output_path, "w", encoding="utf-8-sig", newline="") as handle:
            csv.writer(handle).writerows(self.rows)
        self.total_flushes += 1


def load_csv_rows(csv_path: str) -> list[list[str]]:
    with open(csv_path, "r", encoding="utf-8-sig", newline="") as handle:
        return list(csv.reader(handle))


def connect_sheet() -> Any:
    service_account_file = os.getenv("GOOGLE_SERVICE_ACCOUNT_FILE", "service_account.json")
    spreadsheet_id = os.getenv("SPREADSHEET_ID", "")
    sheet_name = os.getenv("SHEET_NAME", "DATABASE")
    if not spreadsheet_id:
        raise RuntimeError("SPREADSHEET_ID is required.")

    def _open() -> Any:
        gc = gspread.service_account(filename=service_account_file)
        return gc.open_by_key(spreadsheet_id).worksheet(sheet_name)

    return with_sheets_retry(_open, description=f"open worksheet '{sheet_name}'")


# ---------------------------------------------------------------------------
# Search Providers & Resilient HTTP Requests
# ---------------------------------------------------------------------------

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


def result_link(result: dict[str, Any]) -> str:
    return result.get("link") or result.get("url") or ""


def result_title(result: dict[str, Any]) -> str:
    return result.get("title") or result.get("name") or ""


def result_snippet(result: dict[str, Any]) -> str:
    return result.get("snippet") or ""


# ---------------------------------------------------------------------------
# Candidate Discovery & Scoring (Prodi-Aware: TK & TB)
# ---------------------------------------------------------------------------


def build_queries(name: str, known_company: str, prodi: str = "") -> list[str]:
    queries = []
    if known_company:
        queries.append(f'site:linkedin.com/in "{name}" "{known_company}"')
    queries.append(f'site:linkedin.com/in "{name}" "Universitas Indonesia"')
    if prodi.upper().startswith("TB"):
        queries.append(f'site:linkedin.com/in "{name}" "Bioprocess Engineering"')
        queries.append(f'site:linkedin.com/in "{name}" "Teknik Bioproses"')
    else:
        queries.append(f'site:linkedin.com/in "{name}" "Teknik Kimia"')
        queries.append(f'site:linkedin.com/in "{name}" "Chemical Engineering"')
    queries.append(f'site:linkedin.com/in "{name}" "DTK UI"')
    return queries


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
    if "universitas indonesia" in text or "university of indonesia" in text:
        score += 15
    if any(
        term in text
        for term in ("teknik kimia", "chemical engineering", "teknik bioproses", "bioprocess engineering")
    ):
        score += 10
    if known_company and known_company.lower() in text:
        score += 10

    return min(score, 100)


def find_candidates(name: str, known_company: str, prodi: str = "") -> list[Candidate]:
    candidates: dict[str, Candidate] = {}

    for query in build_queries(name, known_company, prodi=prodi):
        results = run_search_query(query)
        for result in results:
            url = clean_linkedin_url(result_link(result))
            if "linkedin.com/in/" not in url:
                continue
            title = result_title(result)
            snippet = result_snippet(result)
            meta_desc = _extract_metatag_description(result)
            scoring_snippet = f"{snippet} {meta_desc}".strip()
            score = score_candidate(name, f"{title} {url}", scoring_snippet, known_company)
            existing = candidates.get(url)
            if not existing or score > existing.score:
                candidates[url] = Candidate(
                    url=url,
                    title=title,
                    snippet=snippet,
                    score=score,
                    raw_result=result,
                )

    return sorted(candidates.values(), key=lambda c: c.score, reverse=True)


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


# ---------------------------------------------------------------------------
# Search Metadata & Existing Headline Extraction (Zero LinkedIn Automation)
# ---------------------------------------------------------------------------


def _clean_field(value: str) -> str:
    if not value:
        return ""
    cleaned = re.sub(r"\s+", " ", value).strip(" ·|-–—.,;:")
    cleaned = re.sub(r"\s*(\.\.\.|…)$", "", cleaned).strip(" ·|-–—.,;:")
    if cleaned.lower() in PLACEHOLDER_VALUES:
        return ""
    return cleaned


def _looks_like_education_only(org: str, role: str = "") -> bool:
    org_lower = org.lower().strip()
    role_lower = role.lower()
    is_edu = org_lower in {"ui", "ft ui", "dtk ui"} or any(
        keyword in org_lower for keyword in EDUCATION_KEYWORDS
    )
    if not is_edu:
        return False
    if any(keyword in role_lower for keyword in ACADEMIC_STAFF_KEYWORDS):
        return False
    return True


def _is_ex_role(text: str) -> bool:
    return bool(re.match(r"^\s*ex[\s\-]+", text, flags=re.IGNORECASE))


def _extract_metatags(result: dict[str, Any]) -> dict[str, str]:
    pagemap = result.get("pagemap")
    if not isinstance(pagemap, dict):
        return {}
    metatags = pagemap.get("metatags")
    if isinstance(metatags, list) and metatags and isinstance(metatags[0], dict):
        return {str(k).lower(): str(v) for k, v in metatags[0].items() if v}
    return {}


def _extract_metatag_description(result: dict[str, Any]) -> str:
    tags = _extract_metatags(result)
    return tags.get("og:description") or tags.get("twitter:description") or tags.get("description") or ""


def _split_role_at_company(text: str) -> tuple[str, str]:
    """Parses 'Role at Company', 'Role di Company', 'Role @ Company', and 'Role @Company'."""
    primary = text.split("|")[0].strip()
    if _is_ex_role(primary):
        return "", ""
    # Support both "Role at/di Company" and "Role @Company" (with or without space after @)
    match = re.match(
        r"^(?P<role>[^|]{2,90}?)\s+(?:(?:at|di)\s+|@\s*)(?P<company>[^|·]{2,90})$",
        primary,
        flags=re.IGNORECASE,
    )
    if not match:
        return "", ""
    return _clean_field(match.group("role")), _clean_field(match.group("company"))


def clean_existing_row_fields(row: list[str]) -> tuple[dict[str, str], list[str]]:
    """Normalizes noisy existing sheet fields ('nan', unparsed '@Company' headlines, company-in-city)."""
    notes: list[str] = []
    raw_company = raw_cell(row, COL_COMPANY)
    company = cell(row, COL_COMPANY)
    role = cell(row, COL_ROLE)
    location = cell(row, COL_LOCATION)
    status = cell(row, COL_STATUS)

    if raw_company.lower() in PLACEHOLDER_VALUES and raw_company != "":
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

    return (
        {
            "status": status,
            "company": company,
            "role": role,
            "location": location,
        },
        notes,
    )


def _parse_linkedin_title(raw_title: str) -> tuple[str, str, str]:
    """Returns (profile_name, role, company) parsed from a LinkedIn page/search title."""
    if not raw_title:
        return "", "", ""

    cleaned = re.sub(
        r"\s*[|\-–—]\s*(?:Profil\s+)?LinkedIn.*$",
        "",
        raw_title.strip(),
        flags=re.IGNORECASE,
    ).strip()
    cleaned = re.sub(r"\s*(\.\.\.|…)$", "", cleaned).strip()
    if not cleaned:
        return "", "", ""

    parts = [p.strip() for p in re.split(r"\s+[-–—]\s+", cleaned) if p.strip()]
    if not parts:
        return "", "", ""

    profile_name = _clean_field(parts[0])
    if len(parts) == 1:
        return profile_name, "", ""

    if len(parts) >= 3:
        raw_role = parts[1]
        raw_company = " - ".join(parts[2:])
        sub_role, sub_company = _split_role_at_company(raw_role)
        role = sub_role or _clean_field(raw_role)
        company = _clean_field(raw_company) or sub_company
        return profile_name, role, company

    headline = parts[1]
    role, company = _split_role_at_company(headline)
    if role or company:
        return profile_name, role, company

    primary_headline = _clean_field(headline.split("|")[0])
    return profile_name, primary_headline, ""


def _parse_structured_description(text: str) -> dict[str, str]:
    """Parses 'Experience: X · Education: Y · Location: Z' (English & Bahasa Indonesia)."""
    extracted = {"company": "", "role": "", "location": ""}
    if not text:
        return extracted

    segments = [seg.strip() for seg in re.split(r"\s*[·•]\s*|\n+", text) if seg.strip()]
    unlabeled: list[str] = []

    for seg in segments:
        exp_match = re.match(r"^(?:Experience|Pengalaman)\s*:\s*(.+)$", seg, flags=re.IGNORECASE)
        if exp_match and not extracted["company"]:
            extracted["company"] = _clean_field(exp_match.group(1))
            continue

        loc_match = re.match(r"^(?:Location|Lokasi)\s*:\s*(.+)$", seg, flags=re.IGNORECASE)
        if loc_match and not extracted["location"]:
            extracted["location"] = _clean_field(loc_match.group(1))
            continue

        if re.match(
            r"^(?:Education|Pendidikan|Connections|Koneksi|\d+\+?\s+(?:connections|koneksi|followers|pengikut))\b",
            seg,
            flags=re.IGNORECASE,
        ):
            continue

        if re.search(
            r"(?:view\s+.+?\s+profile\s+on\s+linkedin|lihat\s+profil\s+.+?\s+di\s+linkedin|"
            r"linkedin\s+is\s+the\s+world|komunitas\s+profesional)",
            seg,
            flags=re.IGNORECASE,
        ):
            continue

        unlabeled.append(seg)

    # Check SerpAPI / Google summary pattern: "<Location> · <Role> · <Company>"
    if not extracted["location"] and unlabeled:
        first = unlabeled[0]
        first_lower = first.lower()
        looks_like_bio_or_edu = any(
            word in first_lower
            for word in (
                "universitas",
                "university",
                "graduate",
                "alumni",
                "student",
                "mahasiswa",
                "engineering",
                "teknik",
                "experience",
                "pengalaman",
            )
        )
        if (
            not looks_like_bio_or_edu
            and ("," in first or "indonesia" in first_lower or "area" in first_lower)
            and len(first) <= 65
            and not re.search(
                r"\b(?:engineer|manager|analyst|director|specialist|officer|intern)\b",
                first,
                re.I,
            )
        ):
            extracted["location"] = _clean_field(first)
            unlabeled = unlabeled[1:]

    for seg in unlabeled:
        r_at, c_at = _split_role_at_company(seg)
        if r_at and c_at:
            if not extracted["role"]:
                extracted["role"] = r_at
            if not extracted["company"]:
                extracted["company"] = c_at
            break

    return extracted


def _parse_rich_extensions(result: dict[str, Any]) -> dict[str, str]:
    """Extracts location/role/company from SerpAPI rich_snippet or Google CSE pagemap hcard/person."""
    extracted = {"company": "", "role": "", "location": ""}

    pagemap = result.get("pagemap")
    if isinstance(pagemap, dict):
        for key in ("person", "hcard"):
            entries = pagemap.get(key)
            if isinstance(entries, list) and entries and isinstance(entries[0], dict):
                entry = entries[0]
                extracted["role"] = extracted["role"] or _clean_field(
                    str(entry.get("role") or entry.get("jobtitle") or "")
                )
                extracted["company"] = extracted["company"] or _clean_field(
                    str(entry.get("org") or entry.get("worksfor") or "")
                )
                extracted["location"] = extracted["location"] or _clean_field(
                    str(entry.get("location") or entry.get("adr") or "")
                )

    rich = result.get("rich_snippet")
    if isinstance(rich, dict):
        top = rich.get("top")
        if isinstance(top, dict):
            exts = top.get("extensions")
            if isinstance(exts, list):
                cleaned_exts = [_clean_field(str(x)) for x in exts if _clean_field(str(x))]
                if len(cleaned_exts) >= 3:
                    extracted["location"] = extracted["location"] or cleaned_exts[0]
                    extracted["role"] = extracted["role"] or cleaned_exts[1]
                    extracted["company"] = extracted["company"] or cleaned_exts[2]
                elif len(cleaned_exts) == 2:
                    if "," in cleaned_exts[0] or "indonesia" in cleaned_exts[0].lower():
                        extracted["location"] = extracted["location"] or cleaned_exts[0]
                        extracted["role"] = extracted["role"] or cleaned_exts[1]
                    else:
                        extracted["role"] = extracted["role"] or cleaned_exts[0]
                        extracted["company"] = extracted["company"] or cleaned_exts[1]

    return extracted


def infer_employment_status(role: str, company: str, existing_status: str = "") -> str:
    """Maps extracted role/company to the tracker dropdown: Kerja / S2/S3 / Wirausaha / Gap Year / Belum Diketahui."""
    role_lower = role.lower()
    if any(keyword in role_lower for keyword in GRADUATE_STUDY_KEYWORDS):
        return "S2/S3"
    if company or role:
        if company and _looks_like_education_only(company, role) and not role:
            return existing_status or "Belum Diketahui"
        if role_lower in {"student", "mahasiswa", "undergraduate student"}:
            return existing_status or "Belum Diketahui"
        if _looks_like_education_only(role, "") and not company:
            return existing_status or "Belum Diketahui"
        return "Kerja"
    return existing_status or "Belum Diketahui"


def extract_profile_from_search_result(result: dict[str, Any]) -> dict[str, str]:
    """Extracts profile_name, company, role, and location from a search engine result item."""
    metatags = _extract_metatags(result)
    best_title = metatags.get("og:title") or metatags.get("twitter:title") or result_title(result)
    meta_desc = _extract_metatag_description(result)
    snippet = result_snippet(result)

    profile_name, title_role, title_company = _parse_linkedin_title(best_title)
    if not (title_role or title_company) and best_title != result_title(result):
        alt_name, alt_role, alt_company = _parse_linkedin_title(result_title(result))
        profile_name = profile_name or alt_name
        title_role = title_role or alt_role
        title_company = title_company or alt_company

    meta_parsed = _parse_structured_description(meta_desc)
    snippet_parsed = _parse_structured_description(snippet)
    rich_parsed = _parse_rich_extensions(result)

    company = (
        meta_parsed["company"]
        or title_company
        or rich_parsed["company"]
        or snippet_parsed["company"]
    )
    role = (
        title_role
        or rich_parsed["role"]
        or meta_parsed["role"]
        or snippet_parsed["role"]
    )
    location = (
        meta_parsed["location"]
        or rich_parsed["location"]
        or snippet_parsed["location"]
    )

    if company and _looks_like_education_only(company, role):
        if not any(k in role.lower() for k in GRADUATE_STUDY_KEYWORDS):
            company = ""
            if _looks_like_education_only(role, ""):
                role = ""
    if role and _looks_like_education_only(role, ""):
        role = ""

    return {
        "profile_name": profile_name,
        "company": company,
        "role": role,
        "location": location,
    }


# ---------------------------------------------------------------------------
# Opt-in Shared Browser Session with Authwall / Challenge Circuit-Breaker
# ---------------------------------------------------------------------------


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


# ---------------------------------------------------------------------------
# Row Pipeline & Offline Audit Mode
# ---------------------------------------------------------------------------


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
    name = cell(row, COL_NAME)
    linkedin_url = clean_linkedin_url(cell(row, COL_LINKEDIN_URL))
    raw_role = cell(row, COL_ROLE)

    cleaned, fix_notes = clean_existing_row_fields(row)
    mismatch_reason = detect_url_name_mismatch(name, linkedin_url, raw_role) if linkedin_url else None

    if mismatch_reason:
        writer.queue(
            row_number,
            f"W{row_number}:Z{row_number}",
            [["URL_MISMATCH", "NEEDS_REVIEW", today, mismatch_reason[:500]]],
        )
        return "URL_MISMATCH", mismatch_reason

    if fix_notes:
        writer.queue(
            row_number,
            f"L{row_number}:O{row_number}",
            [[cleaned["status"], cleaned["company"], cleaned["role"], cleaned["location"]]],
        )
        writer.queue(
            row_number,
            f"W{row_number}:Z{row_number}",
            [[
                "EXISTING_URL" if linkedin_url else "NO_URL",
                "CLEANED" if cleaned["company"] else "NEEDS_ENRICHMENT",
                today,
                "; ".join(fix_notes)[:500],
            ]],
        )
        return "AUTO_CLEANED", "; ".join(fix_notes)

    if not linkedin_url:
        writer.queue(
            row_number,
            f"W{row_number}:Z{row_number}",
            [["MISSING_URL", "PENDING", today, "Needs LinkedIn URL discovery"]],
        )
        return "NEEDS_DISCOVERY", "Missing LinkedIn URL"

    if not cleaned["company"] or not cleaned["role"]:
        writer.queue(
            row_number,
            f"W{row_number}:Z{row_number}",
            [["EXISTING_URL", "PENDING", today, "Has LinkedIn URL; missing company or role"]],
        )
        return "NEEDS_ENRICHMENT", "Has URL, missing company/role"

    return "COMPLETE", ""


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
