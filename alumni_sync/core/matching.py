"""Candidate discovery and confidence scoring, parameterized by institution."""

from __future__ import annotations

from typing import Any, Awaitable, Callable

from .extract import _extract_metatag_description, result_link, result_snippet, result_title
from .models import AlumniRecord, Candidate, InstitutionProfile, MatchResult
from .text import clean_linkedin_url, linkedin_slug, tokenize_name

SearchFn = Callable[[str], list[dict[str, Any]]]
AsyncSearchFn = Callable[[str], Awaitable[list[dict[str, Any]]]]

DEFAULT_INSTITUTION = InstitutionProfile(
    name="Universitas Indonesia",
    aliases=["University of Indonesia"],
    search_aliases=["DTK UI"],
    program_keywords={
        "TK": ["Teknik Kimia", "Chemical Engineering"],
        "TB": ["Bioprocess Engineering", "Teknik Bioproses"],
    },
)

DEFAULT_THRESHOLD = 72


def _program_keywords(institution: InstitutionProfile, program: str) -> list[str]:
    if not institution.program_keywords:
        return []
    upper = (program or "").upper()
    for code, keywords in institution.program_keywords.items():
        if upper.startswith(code.upper()):
            return keywords
    return next(iter(institution.program_keywords.values()))


def build_queries(
    name: str,
    known_company: str,
    prodi: str = "",
    institution: InstitutionProfile = DEFAULT_INSTITUTION,
) -> list[str]:
    queries = []
    if known_company:
        queries.append(f'site:linkedin.com/in "{name}" "{known_company}"')
    queries.append(f'site:linkedin.com/in "{name}" "{institution.name}"')
    for keyword in _program_keywords(institution, prodi):
        queries.append(f'site:linkedin.com/in "{name}" "{keyword}"')
    for alias in institution.search_aliases:
        queries.append(f'site:linkedin.com/in "{name}" "{alias}"')
    return queries


def score_candidate_detailed(
    name: str,
    title: str,
    snippet: str,
    known_company: str,
    institution: InstitutionProfile = DEFAULT_INSTITUTION,
) -> tuple[int, list[str]]:
    text = f"{title} {snippet}".lower()
    name_parts = tokenize_name(name)
    if not name_parts:
        return 0, ["empty name"]

    reasons: list[str] = []
    score = 0
    matched = sum(1 for part in name_parts if part in text)
    name_points = int((matched / len(name_parts)) * 55)
    score += name_points
    reasons.append(f"name tokens {matched}/{len(name_parts)} (+{name_points})")

    if "linkedin.com/in/" in text:
        score += 10
        reasons.append("profile URL (+10)")
    institution_terms = [institution.name, *institution.aliases]
    if any(term.lower() in text for term in institution_terms):
        score += 15
        reasons.append(f"institution '{institution.name}' (+15)")
    all_program_terms = [kw for kws in institution.program_keywords.values() for kw in kws]
    if any(term.lower() in text for term in all_program_terms):
        score += 10
        reasons.append("program keyword (+10)")
    if known_company and known_company.lower() in text:
        score += 10
        reasons.append(f"known company '{known_company}' (+10)")

    return min(score, 100), reasons


def score_candidate(
    name: str,
    title: str,
    snippet: str,
    known_company: str,
    institution: InstitutionProfile = DEFAULT_INSTITUTION,
) -> int:
    return score_candidate_detailed(name, title, snippet, known_company, institution)[0]


def _merge_results(
    candidates: dict[str, Candidate],
    results: list[dict[str, Any]],
    name: str,
    known_company: str,
    institution: InstitutionProfile,
) -> None:
    for result in results:
        url = clean_linkedin_url(result_link(result))
        if "linkedin.com/in/" not in url:
            continue
        title = result_title(result)
        snippet = result_snippet(result)
        meta_desc = _extract_metatag_description(result)
        scoring_snippet = f"{snippet} {meta_desc}".strip()
        score, reasons = score_candidate_detailed(
            name, f"{title} {url}", scoring_snippet, known_company, institution
        )
        existing = candidates.get(url)
        if not existing or score > existing.score:
            candidates[url] = Candidate(
                url=url, title=title, snippet=snippet, score=score, reasons=reasons, raw_result=result
            )


def find_candidates(
    name: str,
    known_company: str,
    prodi: str = "",
    *,
    search: SearchFn,
    institution: InstitutionProfile = DEFAULT_INSTITUTION,
) -> list[Candidate]:
    candidates: dict[str, Candidate] = {}
    for query in build_queries(name, known_company, prodi=prodi, institution=institution):
        _merge_results(candidates, search(query), name, known_company, institution)
    return sorted(candidates.values(), key=lambda c: c.score, reverse=True)


async def afind_candidates(
    name: str,
    known_company: str,
    prodi: str = "",
    *,
    search: AsyncSearchFn,
    institution: InstitutionProfile = DEFAULT_INSTITUTION,
) -> list[Candidate]:
    candidates: dict[str, Candidate] = {}
    for query in build_queries(name, known_company, prodi=prodi, institution=institution):
        _merge_results(candidates, await search(query), name, known_company, institution)
    return sorted(candidates.values(), key=lambda c: c.score, reverse=True)


def classify_match(candidates: list[Candidate], threshold: int = DEFAULT_THRESHOLD) -> MatchResult:
    if not candidates:
        return MatchResult(status="NO_CANDIDATE", best=None, candidates=[])
    best = candidates[0]
    status = "MATCHED" if best.score >= threshold else "NEEDS_REVIEW"
    return MatchResult(status=status, best=best, candidates=candidates)


async def amatch_record(
    record: AlumniRecord,
    *,
    search: AsyncSearchFn,
    institution: InstitutionProfile = DEFAULT_INSTITUTION,
    threshold: int = DEFAULT_THRESHOLD,
) -> MatchResult:
    known_company = record.company or record.known_company
    candidates = await afind_candidates(
        record.name, known_company, record.program, search=search, institution=institution
    )
    return classify_match(candidates, threshold)


async def alookup_profile(
    linkedin_url: str,
    name: str = "",
    *,
    search: AsyncSearchFn,
) -> dict[str, Any] | None:
    """Finds the indexed search result for a known profile URL, without visiting LinkedIn."""
    slug = linkedin_slug(linkedin_url)
    if not slug:
        return None
    queries = [f"site:linkedin.com/in/{slug}"]
    queries.append(f'site:linkedin.com/in "{slug}" "{name}"' if name else f'site:linkedin.com/in "{slug}"')

    target_url = clean_linkedin_url(linkedin_url).lower()
    for query in queries:
        for result in await search(query):
            candidate_url = clean_linkedin_url(result_link(result)).lower()
            if candidate_url == target_url or f"/in/{slug.lower()}/" in candidate_url:
                return result
    return None
