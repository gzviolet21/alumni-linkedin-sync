"""Column layout of the alumni tracker sheet and row <-> record mapping."""

from __future__ import annotations

from datetime import datetime, timedelta

from ..core.constants import PLACEHOLDER_VALUES, TERMINAL_MATCH_STATUSES, TERMINAL_SCRAPE_STATUSES
from ..core.models import AlumniRecord
from ..core.text import parse_sheet_date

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


def raw_cell(row: list[str], column: int) -> str:
    idx = column - 1
    return row[idx].strip() if idx < len(row) else ""


def cell(row: list[str], column: int) -> str:
    value = raw_cell(row, column)
    if value.lower() in PLACEHOLDER_VALUES:
        return ""
    return value


def is_alumni_data_row(row: list[str]) -> bool:
    npm = cell(row, COL_NPM)
    name = cell(row, COL_NAME)
    return bool(npm and npm.isdigit() and name)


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


def row_to_record(row: list[str], row_number: int | None = None) -> AlumniRecord:
    return AlumniRecord(
        name=cell(row, COL_NAME),
        student_id=cell(row, COL_NPM),
        cohort=cell(row, COL_ANGKATAN),
        program=cell(row, COL_PRODI),
        linkedin_url=cell(row, COL_LINKEDIN_URL),
        known_company=cell(row, COL_INTERNSHIP_COMPANY),
        status=cell(row, COL_STATUS),
        company=cell(row, COL_COMPANY),
        role=cell(row, COL_ROLE),
        location=cell(row, COL_LOCATION),
        source_ref=str(row_number) if row_number is not None else "",
    )
