"""Cheap title filter before any AI call, and the fallback score when AI is unavailable."""

import re
from dataclasses import dataclass

from sqlalchemy.orm import Session

from app.scoring.normalize import normalize_company
from app.search.sources import Posting
from app.services.settings import get_setting

_TOO_SENIOR = re.compile(
    r"\b(senior|sr|lead|leader|principal|staff|manager|head|director|architect|vp|chief|expert|experienced)\b"
    r"|בכיר|סניור|ראש צוות|מנהל", re.I)
_EARLY_CAREER = re.compile(
    r"\b(students?|interns?|internship|junior|jr|graduates?|new grad|entry[\s-]level|trainee)\b"
    r"|סטודנט|ג'וניור|גוניור|מתמחה|ללא ניסיון", re.I)
_SOFTWARE = re.compile(r"software|developer|programmer|engineer|מפתח|מתכנת|תוכנה|מהנדס", re.I)


@dataclass(frozen=True)
class Preferences:
    companies: frozenset[str]
    keywords: re.Pattern[str] | None
    company_names: tuple[str, ...]
    keyword_names: tuple[str, ...]
    locations: tuple[str, ...]
    seniority: tuple[str, ...]


def _keyword_pattern(words: list[str]) -> re.Pattern[str] | None:
    # "low level" also finds "low-level"; "systems" also finds "system".
    parts = [r"[\s-]?".join(re.escape(part) for part in re.split(r"[\s-]+", word.strip().removesuffix("s")))
             for word in words if word.strip()]
    return re.compile(r"(?<!\w)(" + "|".join(parts) + ")", re.I) if parts else None


def load_preferences(session: Session) -> Preferences:
    companies = get_setting(session, "target_companies")
    keywords = get_setting(session, "role_keywords")
    return Preferences(
        companies=frozenset(normalize_company(name) for name in companies),
        keywords=_keyword_pattern(keywords),
        company_names=tuple(companies),
        keyword_names=tuple(keywords),
        locations=tuple(get_setting(session, "preferred_locations")),
        seniority=tuple(get_setting(session, "seniority")),
    )


def is_early_career(posting: Posting) -> bool:
    return posting.level == "Student" or bool(_EARLY_CAREER.search(posting.title))


def is_target(posting: Posting, prefs: Preferences) -> bool:
    return normalize_company(posting.company) in prefs.companies


def has_keyword(posting: Posting, prefs: Preferences) -> bool:
    return bool(prefs.keywords and prefs.keywords.search(posting.title))


def is_candidate(posting: Posting, prefs: Preferences) -> bool:
    if posting.level not in ("", "Engineer", "Student") or _TOO_SENIOR.search(posting.title):
        return False
    return (
        is_early_career(posting)
        or has_keyword(posting, prefs)
        or (is_target(posting, prefs) and bool(_SOFTWARE.search(posting.title)))
    )


def keyword_score(posting: Posting, prefs: Preferences) -> int:
    """Used when AI can't judge. With the default threshold of 70, only
    student / junior titles get through: a title alone says too little otherwise."""
    return (35 + (35 if is_early_career(posting) else 0)
            + (20 if has_keyword(posting, prefs) else 0)
            + (10 if is_target(posting, prefs) else 0))
