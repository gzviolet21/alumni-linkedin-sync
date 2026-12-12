"""Extract profile fields from normalized search results (no LinkedIn access)."""

from __future__ import annotations

import re
from typing import Any

from .constants import GRADUATE_STUDY_KEYWORDS
from .models import ProfileFields
from .text import _clean_field, _looks_like_education_only, _split_role_at_company


def result_link(result: dict[str, Any]) -> str:
    return result.get("link") or result.get("url") or ""


def result_title(result: dict[str, Any]) -> str:
    return result.get("title") or result.get("name") or ""


def result_snippet(result: dict[str, Any]) -> str:
    return result.get("snippet") or ""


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


def extract_profile_fields(result: dict[str, Any], existing_status: str = "") -> ProfileFields:
    """Typed wrapper over extract_profile_from_search_result that records field provenance."""
    fields = extract_profile_from_search_result(result)

    metatags = _extract_metatags(result)
    title_text = " ".join(
        t for t in (metatags.get("og:title"), metatags.get("twitter:title"), result_title(result)) if t
    )
    meta_text = _extract_metatag_description(result)
    rich = _parse_rich_extensions(result)
    snippet_text = result_snippet(result)

    provenance: dict[str, str] = {}
    for key in ("company", "role", "location"):
        value = fields.get(key, "")
        if not value:
            continue
        if value in meta_text:
            provenance[key] = "metatag"
        elif value in title_text:
            provenance[key] = "title"
        elif value == rich.get(key):
            provenance[key] = "rich_snippet"
        elif value in snippet_text:
            provenance[key] = "snippet"
        else:
            provenance[key] = "derived"

    status = infer_employment_status(fields["role"], fields["company"], existing_status)
    return ProfileFields(
        profile_name=fields["profile_name"],
        company=fields["company"],
        role=fields["role"],
        location=fields["location"],
        status=status,
        provenance=provenance,
    )
