import re
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Protocol

import structlog
from pydantic import BaseModel

from teky.domain.enums import ContactKind
from teky.domain.jobs import normalize_company_name, normalize_text
from teky.llm.base import LLM, LLMError
from teky.llm.untrusted import UNTRUSTED_NOTE, untrusted
from teky.network.candidates import ContactCandidate

log = structlog.get_logger()

_RECRUITER = re.compile(
    r"recruit|talent acquisition|talent partner|sourcer|sourcing|university relations"
    r"|campus|early careers?|emerging talent|university programs",
    re.I,
)
_UNIVERSITY = re.compile(
    r"university|campus|early careers?|emerging talent|college|new grad|intern", re.I
)
_ENG_WORDS = (
    r"engineering|software|platform|infrastructure|technology|technical|data|machine learning"
    r"|ml|ai|security|backend|frontend|mobile|devops|reliability|developer"
)
_MANAGER = re.compile(
    rf"\b(?:engineering manager|software (?:development )?manager|manager,? (?:{_ENG_WORDS})"
    rf"|(?:{_ENG_WORDS}) manager|(?:director|head|vp|vice president)\b.*\b(?:{_ENG_WORDS})"
    r"|cto|chief technology officer|co-?founder|founder|tech lead|team lead)\b",
    re.I,
)
_ENGINEER = re.compile(
    r"\b(?:engineer|developer|programmer|sre|architect|scientist|swe|technologist)\b", re.I
)
_TEAM = re.compile(
    "(?:,|\\s[-\u2013\u2014|]\\s|\\bon the\\b|\\bteam:)\\s*(?P<team>[^,|]+?)(?:\\s+team)?$", re.I
)
_TEAM_OF = re.compile(r"\b(?:of|for)\s+(?P<team>[A-Z][\w &/+-]+?)(?:\s+team)?$")
# Words in a job title that say nothing about which team it is on.
_GENERIC = frozenset(
    {
        "software", "engineer", "engineering", "developer", "development", "senior", "sr",
        "junior", "jr", "staff", "principal", "lead", "intern", "internship", "new", "grad",
        "graduate", "entry", "level", "associate", "i", "ii", "iii", "iv", "and", "of", "the",
        "for", "full", "time", "part", "summer", "fall", "spring", "winter", "co", "op",
        "remote", "hybrid", "us", "usa", "team", "manager", "member", "technical", "role",
        "early", "career", "university", "program", "position", "a", "an", "in", "on",
    }
)  # fmt: skip

SYSTEM = f"""\
You sort people at a company by their job title into: recruiter (recruiting, talent acquisition,
university relations), hiring_manager (manages or leads engineers: engineering managers, heads of
engineering, CTOs, founders of small companies), engineer (builds software or does technical
work) or other (everyone else). Answer for every title given, copying each title exactly.

{UNTRUSTED_NOTE}"""


class TitleKind(BaseModel):
    title: str
    kind: ContactKind


class TitleKinds(BaseModel):
    titles: list[TitleKind]


def kind_from_title(title: str | None) -> ContactKind | None:
    if not title:
        return None
    if _RECRUITER.search(title):
        return ContactKind.RECRUITER
    if _MANAGER.search(title):
        return ContactKind.HIRING_MANAGER
    if _ENGINEER.search(title):
        return ContactKind.ENGINEER
    return None


def is_university_recruiter(kind: ContactKind, title: str | None) -> bool:
    return kind is ContactKind.RECRUITER and bool(title and _UNIVERSITY.search(title))


def team_from_title(title: str | None, company_name: str) -> str | None:
    if not title:
        return None
    match = _TEAM.search(title) or _TEAM_OF.search(title)
    if match is None:
        return None
    team = match["team"].strip()
    # "Engineering Manager, Engineering" or "Recruiter - Acme" name no team.
    words = set(normalize_text(team).split())
    if not words - _GENERIC or len(team) > 80:
        return None
    return None if normalize_company_name(team) == normalize_company_name(company_name) else team


def team_keywords(job_title: str | None) -> set[str]:
    words = set(normalize_text(job_title).split())
    return {w for w in words - _GENERIC if not w.isdigit()}


async def classify(
    candidates: Sequence[ContactCandidate], llm: LLM, model: str
) -> dict[str, ContactKind]:
    """Kind per candidate key: title rules first, the fast model for titles they can't place."""
    kinds: dict[str, ContactKind] = {}
    unknown: dict[str, list[str]] = {}
    for cand in candidates:
        by_rule = kind_from_title(cand.title)
        if by_rule in (ContactKind.RECRUITER, ContactKind.HIRING_MANAGER):
            kinds[cand.key] = by_rule
        elif cand.alumni:
            kinds[cand.key] = ContactKind.ALUMNI
        elif by_rule is not None or cand.kind_hint is not None:
            kinds[cand.key] = by_rule or cand.kind_hint or ContactKind.OTHER
        elif cand.title:
            unknown.setdefault(cand.title, []).append(cand.key)
        else:
            kinds[cand.key] = ContactKind.OTHER
    if unknown:
        answered = await _ask(llm, model, list(unknown))
        for title, keys in unknown.items():
            for key in keys:
                kinds[key] = answered.get(title, ContactKind.OTHER)
    return kinds


async def _ask(llm: LLM, model: str, titles: list[str]) -> dict[str, ContactKind]:
    try:
        result = await llm.structured(
            system=SYSTEM,
            messages=[
                {"role": "user", "content": untrusted("\n".join(titles), source="job titles")}
            ],
            schema=TitleKinds,
            model=model,
            cache_system=True,
        )
    except LLMError as exc:
        log.info("contacts.classify_failed", error=str(exc))
        return {}
    asked = set(titles)
    # The model can only label titles it was asked about; it can't make someone an alumnus.
    return {
        t.title: t.kind
        for t in result.titles
        if t.title in asked and t.kind is not ContactKind.ALUMNI
    }


class Rankable(Protocol):
    @property
    def kind(self) -> ContactKind: ...
    @property
    def title(self) -> str | None: ...
    @property
    def team(self) -> str | None: ...
    @property
    def confidence(self) -> float: ...
    @property
    def email_confidence(self) -> float | None: ...
    @property
    def alumni(self) -> bool: ...


@dataclass(frozen=True, slots=True)
class Tier:
    rank: int
    reason: str


def tier(contact: Rankable, keywords: set[str]) -> Tier:
    on_team = bool(keywords) and bool(
        keywords & set(normalize_text(f"{contact.team or ''} {contact.title or ''}").split())
    )
    kind = contact.kind
    tiers = (
        (is_university_recruiter(kind, contact.title), "university recruiter"),
        (kind is ContactKind.RECRUITER, "recruiter"),
        (kind is ContactKind.HIRING_MANAGER and on_team, "hiring manager on the team"),
        (kind is ContactKind.ENGINEER and on_team, "engineer on the team"),
        (kind is ContactKind.ALUMNI or contact.alumni, "alumni"),
        (kind is ContactKind.HIRING_MANAGER, "hiring manager"),
        (kind is ContactKind.ENGINEER, "engineer"),
    )
    # Alumni who are also something more useful keep that rank, and say both.
    for index, (matches, reason) in enumerate(tiers):
        if matches:
            also = ", alumni" if contact.alumni and reason != "alumni" else ""
            return Tier(index, reason + also)
    return Tier(len(tiers), "other")


def rank[C: Rankable](contacts: Sequence[C], job_title: str | None = None) -> list[tuple[C, Tier]]:
    """Best first for reaching out about a job: recruiters, then the job's team, then alumni."""
    keywords = team_keywords(job_title)
    tiers = [(c, tier(c, keywords)) for c in contacts]
    return sorted(
        tiers, key=lambda ct: (ct[1].rank, -ct[0].confidence, -(ct[0].email_confidence or 0.0))
    )
