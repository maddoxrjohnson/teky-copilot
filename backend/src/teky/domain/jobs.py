import hashlib
import re
import unicodedata
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any
from urllib.parse import urlsplit

from teky.domain.enums import AtsProvider, JobSource, Workplace

_NON_WORD = re.compile(r"[\W_]+")
_ACCENTS = re.compile("[\u0300-\u036f]")
_COMPANY_SUFFIXES = frozenset({"inc", "llc", "ltd", "corp", "corporation", "co", "plc", "gmbh"})

# Anything shorter is an alert's teaser line, too little to score or tailor a resume against.
DESCRIPTION_MIN_CHARS = 200
DESCRIPTION_MAX_CHARS = 30_000


# Job search sites whose links only redirect to the real posting, which Teky never follows:
# by a host label (adzuna.com, adzuna.co.uk), or by a domain whose name others share.
AGGREGATORS = frozenset({"adzuna"})
AGGREGATOR_DOMAINS = frozenset(
    {"simplify.jobs", "zapply.jobs", "vansh.nyc", "jobright.ai", "jobicy.com"}
)


def aggregator_link(url: str | None) -> bool:
    host = (urlsplit(url or "").hostname or "").lower()
    if any(host == domain or host.endswith(f".{domain}") for domain in AGGREGATOR_DOMAINS):
        return True
    return any(label in AGGREGATORS for label in host.split("."))


def usable_description(text: str | None) -> bool:
    return text is not None and len(text.strip()) >= DESCRIPTION_MIN_CHARS


def normalize_text(value: str | None) -> str:
    if not value:
        return ""
    # Casefold on both sides of NFKD: before, so "ß" becomes "ss"; after, because compatibility
    # forms like "℠" decompose to capitals. Only the generic diacritics block is stripped: other
    # combining marks carry meaning (Japanese dakuten turn カ into ガ) and are recomposed.
    decomposed = unicodedata.normalize("NFKD", value.casefold())
    folded = unicodedata.normalize("NFC", _ACCENTS.sub("", decomposed)).casefold()
    return " ".join(_NON_WORD.sub(" ", folded).split())


def normalize_company_name(name: str) -> str:
    words = normalize_text(name).split()
    while len(words) > 1 and words[-1] in _COMPANY_SUFFIXES:
        words.pop()
    # A name made only of punctuation must not collide with every other such name on "".
    return " ".join(words) or name.strip().casefold()


def dedupe_key(company: str, title: str, location: str | None) -> str:
    parts = (normalize_company_name(company), normalize_text(title), normalize_text(location))
    return hashlib.sha256("|".join(parts).encode()).hexdigest()


@dataclass(frozen=True, slots=True)
class JobPosting:
    company_name: str
    title: str
    apply_url: str
    source: JobSource
    external_id: str
    url: str
    location: str | None = None
    workplace: Workplace = Workplace.UNKNOWN
    description: str | None = None
    ats_provider: AtsProvider | None = None
    ats_job_id: str | None = None
    posted_at: datetime | None = None
    raw: dict[str, Any] = field(default_factory=dict)

    @property
    def dedupe_key(self) -> str:
        return dedupe_key(self.company_name, self.title, self.location)
