import asyncio
from collections import Counter
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass
from enum import StrEnum

import dns.asyncresolver
import dns.exception
import dns.resolver
import httpx
import structlog

from teky.domain.contacts import name_parts
from teky.domain.enums import EmailStatus

log = structlog.get_logger()

HUNTER_API = "https://api.hunter.io/v2"

# Whether a domain accepts mail at all; None when DNS couldn't say either way.
type MxCheck = Callable[[str], Awaitable[bool | None]]


class Pattern(StrEnum):
    FIRST_DOT_LAST = "first.last"
    FLAST = "flast"
    FIRST = "first"
    FIRSTL = "firstl"
    FIRST_UNDERSCORE_LAST = "first_last"


# Most common first, so ties go to the likelier pattern.
PATTERNS = tuple(Pattern)
_HUNTER_PATTERNS = {
    "{first}.{last}": Pattern.FIRST_DOT_LAST,
    "{f}{last}": Pattern.FLAST,
    "{first}": Pattern.FIRST,
    "{first}{l}": Pattern.FIRSTL,
    "{first}_{last}": Pattern.FIRST_UNDERSCORE_LAST,
}


def local_part(pattern: Pattern, first: str, last: str) -> str:
    match pattern:
        case Pattern.FIRST_DOT_LAST:
            return f"{first}.{last}"
        case Pattern.FLAST:
            return f"{first[0]}{last}"
        case Pattern.FIRST:
            return first
        case Pattern.FIRSTL:
            return f"{first}{last[0]}"
        case Pattern.FIRST_UNDERSCORE_LAST:
            return f"{first}_{last}"


def patterns_for(full_name: str, email: str) -> list[Pattern]:
    parts = name_parts(full_name)
    if parts is None or "@" not in email:
        return []
    local = email.split("@", 1)[0].lower()
    # mary.smith-jones@ and mary.smithjones@ both teach first.last.
    forms = {local, local.replace("-", "")}
    return [p for p in PATTERNS if local_part(p, *parts) in forms]


@dataclass(frozen=True, slots=True)
class DomainPattern:
    pattern: Pattern
    # Known addresses on the domain that follow it; a pattern Hunter reports counts as two.
    support: int


def learn_pattern(
    domain: str, known: Iterable[tuple[str, str]], reported: Pattern | None = None
) -> DomainPattern | None:
    votes: Counter[Pattern] = Counter()
    if reported is not None:
        votes[reported] += 2
    for full_name, email in known:
        if email.lower().endswith(f"@{domain}"):
            votes.update(patterns_for(full_name, email))
    if not votes:
        return None
    best = max(PATTERNS, key=lambda p: (votes[p], -PATTERNS.index(p)))
    return DomainPattern(best, votes[best])


def hunter_pattern(value: str | None) -> Pattern | None:
    return _HUNTER_PATTERNS.get(value or "")


@dataclass(frozen=True, slots=True)
class EmailGuess:
    email: str | None
    status: EmailStatus
    confidence: float


def infer_email(
    full_name: str,
    domain: str,
    *,
    published: str | None,
    pattern: DomainPattern | None,
    has_mx: bool | None,
    verifier_available: bool,
) -> EmailGuess:
    if published:
        return EmailGuess(published, EmailStatus.LIKELY, 0.9)
    parts = name_parts(full_name)
    if parts is None:
        return EmailGuess(None, EmailStatus.UNVERIFIED, 0.0)
    if has_mx is False:
        return EmailGuess(None, EmailStatus.INVALID, 0.0)
    chosen = pattern.pattern if pattern else Pattern.FIRST_DOT_LAST
    email = f"{local_part(chosen, *parts)}@{domain}"
    if pattern is None:
        confidence, status = 0.3, EmailStatus.UNVERIFIED
    else:
        confidence = min(0.5 + 0.1 * pattern.support, 0.8)
        status = EmailStatus.LIKELY if pattern.support >= 2 else EmailStatus.UNVERIFIED
    if has_mx is None:
        confidence -= 0.1
    if not verifier_available:
        # Nothing will ever confirm a guess, so it is worth less than one awaiting verification.
        confidence *= 0.8
    return EmailGuess(email, status, round(confidence, 2))


def apply_verification(guess: EmailGuess, result: str, score: float | None) -> EmailGuess:
    if result == "valid":
        return EmailGuess(guess.email, EmailStatus.VERIFIED, max(guess.confidence, 0.95))
    if result == "invalid":
        return EmailGuess(guess.email, EmailStatus.INVALID, 0.0)
    if result == "accept_all":
        # The server says yes to every address, so the pattern evidence is all there is.
        return guess
    if score is not None and score < 30:
        return EmailGuess(guess.email, guess.status, round(guess.confidence * 0.7, 2))
    return guess


async def dns_mx_check(domain: str) -> bool | None:
    resolver = dns.asyncresolver.Resolver()
    resolver.lifetime = 5.0
    try:
        answer = await resolver.resolve(domain, "MX")
    except (dns.resolver.NXDOMAIN, dns.resolver.NoAnswer):
        return False
    except dns.exception.DNSException as exc:
        log.info("contacts.mx_failed", domain=domain, error=str(exc))
        return None
    # A null MX (RFC 7505) is a domain saying it takes no mail.
    return any(str(record.exchange) not in (".", "") for record in answer)


class MxCache:
    def __init__(self, check: MxCheck) -> None:
        self.check = check
        self._seen: dict[str, asyncio.Task[bool | None]] = {}

    async def __call__(self, domain: str) -> bool | None:
        domain = domain.lower()
        if domain not in self._seen:
            self._seen[domain] = asyncio.ensure_future(self.check(domain))
        return await self._seen[domain]


@dataclass(frozen=True, slots=True)
class HunterDomain:
    pattern: Pattern | None
    emails: list[tuple[str, str]]


def _failure(exc: Exception) -> dict[str, object]:
    # Never str(exc): an HTTP error's message carries the request URL, and with it the address.
    status = exc.response.status_code if isinstance(exc, httpx.HTTPStatusError) else None
    return {"error": type(exc).__name__, "status": status}


# Verification goes through Hunter's API; Teky never talks to the company's mail servers.
class Hunter:
    def __init__(self, http: httpx.AsyncClient, api_key: str) -> None:
        self.http = http
        # A header, not the documented query parameter, so the key stays out of URLs and logs.
        self.headers = {"X-API-KEY": api_key}

    async def domain_search(self, domain: str) -> HunterDomain | None:
        try:
            response = await self.http.get(
                f"{HUNTER_API}/domain-search",
                # The free plan rejects anything above 10.
                params={"domain": domain, "limit": 10},
                headers=self.headers,
            )
            response.raise_for_status()
            data = response.json()["data"]
        except (httpx.HTTPError, ValueError, KeyError) as exc:
            log.info("contacts.hunter_domain_failed", domain=domain, **_failure(exc))
            return None
        emails = [
            (f"{e['first_name']} {e['last_name']}", e["value"].lower())
            for e in data.get("emails") or []
            if e.get("first_name") and e.get("last_name") and e.get("value")
        ]
        return HunterDomain(hunter_pattern(data.get("pattern")), emails)

    async def verify(self, email: str) -> tuple[str, float | None] | None:
        try:
            response = await self.http.get(
                f"{HUNTER_API}/email-verifier", params={"email": email}, headers=self.headers
            )
            response.raise_for_status()
            data = response.json()["data"]
        except (httpx.HTTPError, ValueError, KeyError) as exc:
            log.info("contacts.hunter_verify_failed", **_failure(exc))
            return None
        score = data.get("score")
        return str(data.get("status") or data.get("result") or "unknown"), (
            float(score) if score is not None else None
        )
