"""Pure text helpers: URL normalization, names, dates, field cleanup."""

from __future__ import annotations

import re
from datetime import date, datetime
from urllib.parse import urlsplit, urlunsplit

from .constants import ACADEMIC_STAFF_KEYWORDS, EDUCATION_KEYWORDS, PLACEHOLDER_VALUES, WRONG_MAJOR_KEYWORDS


def normalize_value(value: str) -> str:
    """Strips whitespace and maps placeholder strings ('nan', '-', ...) to ''."""
    stripped = (value or "").strip()
    return "" if stripped.lower() in PLACEHOLDER_VALUES else stripped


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
