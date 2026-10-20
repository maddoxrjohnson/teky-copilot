import re
from dataclasses import dataclass, field, replace
from enum import StrEnum

from teky.domain.contacts import contact_key
from teky.domain.enums import ContactKind


class Source(StrEnum):
    TEAM_PAGE = "team_page"
    GITHUB = "github"
    WEB_SEARCH = "web_search"


# The order fields are trusted in when sources disagree: a company's own page knows titles best.
_TRUST = (Source.TEAM_PAGE, Source.WEB_SEARCH, Source.GITHUB)

_NAME_WORD = re.compile("^[^\\W\\d_][^\\W\\d_'\u2019.-]*(?:['\u2019.-][^\\W\\d_]*)*\\.?$")
# Headings on team pages that look like two capitalized words but aren't anyone's name.
_NOT_NAME_WORDS = frozenset(
    {
        "about",
        "our",
        "the",
        "team",
        "teams",
        "meet",
        "leadership",
        "people",
        "company",
        "careers",
        "contact",
        "join",
        "us",
        "values",
        "mission",
        "news",
        "blog",
        "board",
        "directors",
        "advisors",
        "investors",
        "founders",
        "story",
        "who",
        "we",
        "are",
        "open",
        "roles",
        "read",
        "more",
        "learn",
        "privacy",
        "policy",
        "terms",
        "home",
        "products",
        "solutions",
        "engineering",
        "management",
        "executive",
        "linkedin",
        "github",
        "twitter",
    }
)


# "Software Engineer" is two capitalized words too.
_ROLE_WORD = re.compile(
    r"\b(?:engineer\w*|manager|recruit\w*|director|officer|founder|president|developer|designer"
    r"|scientist|chief|ceo|cto|coo|cfo|vp|analyst|architect|specialist|coordinator|intern|head"
    r"|lead|partner)\b",
    re.I,
)


def looks_like_name(text: str) -> bool:
    words = text.split()
    if not 2 <= len(words) <= 4 or len(text) > 60 or _ROLE_WORD.search(text):
        return False
    if any(w.casefold().strip(".,") in _NOT_NAME_WORDS for w in words):
        return False
    return all(_NAME_WORD.match(w) and w[0].isupper() for w in words)


@dataclass(slots=True)
class ContactCandidate:
    full_name: str
    source: Source
    confidence: float
    source_url: str | None = None
    title: str | None = None
    team: str | None = None
    linkedin_url: str | None = None
    github_login: str | None = None
    email: str | None = None
    # Set when what was found says the person went to the user's school.
    alumni: bool = False
    # A source that only ever finds one kind of person (GitHub finds engineers).
    kind_hint: ContactKind | None = None
    sources: list[Source] = field(default_factory=list)

    def __post_init__(self) -> None:
        if not self.sources:
            self.sources = [self.source]

    @property
    def key(self) -> str:
        return contact_key(self.full_name)


def merge_candidates(candidates: list[ContactCandidate]) -> list[ContactCandidate]:
    ordered = sorted(candidates, key=lambda c: (_TRUST.index(c.source), -c.confidence))
    merged: dict[str, ContactCandidate] = {}
    for cand in ordered:
        current = merged.get(cand.key)
        if current is None:
            merged[cand.key] = replace(cand, sources=[cand.source])
            continue
        for name in ("title", "team", "linkedin_url", "github_login", "email", "source_url"):
            if getattr(current, name) is None:
                setattr(current, name, getattr(cand, name))
        current.alumni = current.alumni or cand.alumni
        current.kind_hint = current.kind_hint or cand.kind_hint
        # The longer spelling usually carries the middle name or accents the other one dropped.
        if len(cand.full_name) > len(current.full_name):
            current.full_name = cand.full_name
        if cand.source not in current.sources:
            current.sources.append(cand.source)
            # Found independently by two sources is better evidence than either alone.
            current.confidence = min(0.98, max(current.confidence, cand.confidence) + 0.1)
        else:
            current.confidence = max(current.confidence, cand.confidence)
    return list(merged.values())
