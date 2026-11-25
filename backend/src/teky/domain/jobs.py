import hashlib
import re
import unicodedata
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any
from urllib.parse import parse_qs, quote, urlsplit

from teky.domain.enums import AtsProvider, JobSource, Workplace

_NON_WORD = re.compile(r"[\W_]+")
_ACCENTS = re.compile("[\u0300-\u036f]")
_COMPANY_SUFFIXES = frozenset({"inc", "llc", "ltd", "corp", "corporation", "co", "plc", "gmbh"})
# Extra trailing words that name the same firm when matching a company to a known board. They are
# dropped only while 2+ non-suffix words remain: "Acme International" and "Acme Corp International"
# are not "Acme".
_MATCH_WORDS = frozenset({"careers", "jobs", "international", "intl", "company"})
# Names that are the same firm but differ by more than a suffix. Two names match only when their
# keys are equal after trailing words are dropped: "General Dynamics" and "General Dynamics
# Information Technology" hire separately.
_SAME_FIRM = {"booz allen hamilton": "booz allen"}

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


def greenhouse_hosted_form(
    apply_url: str,
    job_provider: AtsProvider | None,
    job_id: str | None,
    company_provider: AtsProvider | None,
    slug: str | None,
) -> str | None:
    """Greenhouse's own form for a job whose careers-page link (gh_jid) is already known to be
    on a Greenhouse board; the page's own iframe loads this URL. Not /<board>/jobs/<id>, which
    redirects back to the company page for boards set up that way."""
    if job_provider != AtsProvider.GREENHOUSE or company_provider != AtsProvider.GREENHOUSE:
        return None
    if not (job_id and slug):
        return None
    host = (urlsplit(apply_url).hostname or "").lower()
    if host == "greenhouse.io" or host.endswith(".greenhouse.io"):
        return None
    if job_id not in parse_qs(urlsplit(apply_url).query).get("gh_jid", []):
        return None
    return (
        "https://job-boards.greenhouse.io/embed/job_app"
        f"?for={quote(slug, safe='')}&token={quote(job_id, safe='')}"
    )


# Query parameters that name the job on boards serving every job from one path.
_JOB_PARAMETERS = frozenset({"job", "gh_jid"})
_STEP_SEGMENTS = frozenset({"apply", "application", "job"})


def names_listing(url: str) -> bool:
    """Whether the link points at one listing: a board's job parameter, or an id in the path
    (12345, a uuid, R12345, Title_R123). A bare careers page names none."""
    parts = urlsplit(url)
    if _JOB_PARAMETERS & parse_qs(parts.query).keys():
        return True
    segments = parts.path.rstrip("/").split("/")
    # Some boards put a step after the id (.../<uuid>/apply), or the id then a slug
    # (.../4321/backend-engineer/job).
    while len(segments) > 1 and segments[-1].lower() in _STEP_SEGMENTS:
        segments.pop()
    if any(c.isdigit() for c in segments[-1]):
        return True
    return len(segments) > 2 and segments[-2].isdigit()


def same_url(seen: str | None, known: str | None) -> bool:
    if not seen or not known:
        return False
    ss, sk = urlsplit(seen), urlsplit(known)
    if (ss.netloc.lower(), ss.path.rstrip("/")) != (sk.netloc.lower(), sk.path.rstrip("/")):
        return False
    # Tracking parameters sit on one side only, so only a parameter both carry can tell two
    # jobs apart. An address without the board's job parameter is the page, not a job on it.
    qs, qk = parse_qs(ss.query), parse_qs(sk.query)
    named_in_path = set(sk.path.split("/"))
    for key in _JOB_PARAMETERS & qk.keys():
        if key not in qs and not named_in_path & set(qk[key]):
            return False
    return all(qs[key] == qk[key] for key in qs.keys() & qk.keys())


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


def company_match_key(name: str) -> str:
    words = normalize_company_name(name).split()
    while (len(words) > 1 and words[-1] in _COMPANY_SUFFIXES) or (
        len(words) > 2
        and words[-1] in _MATCH_WORDS
        and len([w for w in words[:-1] if w not in _COMPANY_SUFFIXES]) >= 2
    ):
        words.pop()
    key = " ".join(words)
    return _SAME_FIRM.get(key, key)


def alias_of[T](name: str, keyed: Iterable[tuple[str, T]]) -> T | None:
    """The value of the one (match key, value) pair that is unambiguously the same firm as `name`,
    else None: when in doubt, no match, since a wrong one would tie a job to another firm's
    listing."""
    key = company_match_key(name)
    found = [value for candidate_key, value in keyed if candidate_key == key]
    return found[0] if len(found) == 1 else None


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
