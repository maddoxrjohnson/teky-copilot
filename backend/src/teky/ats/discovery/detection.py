import re
from collections import Counter
from urllib.parse import unquote, urljoin

import httpx
from selectolax.lexbor import LexborHTMLParser

from teky.ats import icims, oracle, successfactors, taleo
from teky.domain.enums import AtsProvider
from teky.http import is_blocked_host

Found = tuple[AtsProvider, str]

_SLUG = r"([A-Za-z0-9][A-Za-z0-9_.-]*)"
_EMBEDS: tuple[tuple[AtsProvider, re.Pattern[str]], ...] = (
    (
        AtsProvider.GREENHOUSE,
        re.compile(
            r"(?:boards|job-boards)(?:\.eu)?\.greenhouse\.io/embed/job_board(?:/js)?\?for=" + _SLUG
        ),
    ),
    (
        AtsProvider.GREENHOUSE,
        re.compile(r"(?:boards|job-boards)(?:\.eu)?\.greenhouse\.io/" + _SLUG),
    ),
    (AtsProvider.GREENHOUSE, re.compile(r"boards-api\.greenhouse\.io/v1/boards/" + _SLUG)),
    (AtsProvider.LEVER, re.compile(r"jobs(?:\.eu)?\.lever\.co/" + _SLUG)),
    (AtsProvider.ASHBY, re.compile(r"jobs\.ashbyhq\.com/" + _SLUG)),
    (AtsProvider.ASHBY, re.compile(r"api\.ashbyhq\.com/posting-api/job-board/" + _SLUG)),
    (AtsProvider.SMARTRECRUITERS, re.compile(r"(?:careers|jobs)\.smartrecruiters\.com/" + _SLUG)),
)
_WORKDAY = (
    re.compile(r"([a-z0-9-]+)\.(wd\d+)\.myworkdayjobs\.com/wday/cxs/[a-z0-9-]+/([A-Za-z0-9_-]+)"),
    re.compile(
        r"([a-z0-9-]+)\.(wd\d+)\.myworkdayjobs\.com/(?:[a-z]{2}-[A-Z]{2}/)?(?!wday/)([A-Za-z0-9_-]+)"
    ),
)
# Each iCIMS customer has its own host, like careers-acme.icims.com. Only job links count: its
# pages also load from cdn02.icims.com and the like, more often than they link to jobs.
_ICIMS = re.compile(
    r"(?<![A-Za-z0-9-])([A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?)\.icims\.com/jobs\b"
)
# A Taleo career section is <tenant>.taleo.net/careersection/<section>/<page>.ftl. The host
# alone is the staff side, and other paths under /careersection/ are its API and sign-in.
_TALEO = re.compile(
    r"(?<![A-Za-z0-9.-])([A-Za-z0-9-]+)\.taleo\.net/careersection/([A-Za-z0-9_-]+)/[a-z]+\.ftl\b",
    re.IGNORECASE,
)
# An Oracle career site is <host>.oraclecloud.com/hcmUI/CandidateExperience/<lang>/sites/<site>,
# with its job pages under it. The host alone, and its API, name no site.
_ORACLE = re.compile(
    r"(?<![A-Za-z0-9.-])((?:[A-Za-z0-9-]+\.)+oraclecloud\.com)(?::443)?"
    r"/hcmUI/CandidateExperience/[A-Za-z]{2}(?:[-_][A-Za-z]{2})?/sites/([A-Za-z0-9_]+)"
    r"(?![A-Za-z0-9_-])",
    re.IGNORECASE,
)
_WORKDAY_SITE = re.compile(
    r"(wd\d+)\.myworkdaysite\.com/(?:[a-z]{2}-[A-Z]{2}/)?recruiting/([a-z0-9-]+)/([A-Za-z0-9_-]+)"
)
_ATS_DOMAINS = {
    AtsProvider.GREENHOUSE: ("greenhouse.io",),
    AtsProvider.LEVER: ("lever.co",),
    AtsProvider.ASHBY: ("ashbyhq.com",),
    AtsProvider.SMARTRECRUITERS: ("smartrecruiters.com",),
    AtsProvider.WORKDAY: ("myworkdayjobs.com", "myworkdaysite.com"),
    AtsProvider.ICIMS: ("icims.com",),
    AtsProvider.TALEO: ("taleo.net",),
    AtsProvider.ORACLE: ("oraclecloud.com",),
}
# Path segments that show up after an ATS host without naming a board.
_NOT_SLUGS = frozenset(
    {"embed", "js", "api", "v1", "static", "assets", "favicon.ico", "oauth", "login"}
)
_CAREER_LINK = re.compile(r"\b(search|jobs?|careers?|openings|positions|opportunities)\b", re.I)
_SEARCH_LINK = re.compile(r"search|results|all jobs|openings", re.I)


def detect_embedded_ats(text: str) -> Found | None:
    # Boards embedded through JSON config arrive with escaped slashes.
    text = text.replace("\\/", "/")
    return _oracle_page(text) or _most_linked(text)


def ats_board(url: str | None) -> Found | None:
    """The board a link is on, when it's on an ATS Teky knows."""
    try:
        parts = httpx.URL(url or "")
    except httpx.InvalidURL:
        return None
    host = parts.host.lower()
    if parts.scheme not in ("http", "https") or not host or is_blocked_host(host):
        return None
    # A query or path can carry another site's address, so the board must be on the host
    # itself. The path comes first; a sign-in link may carry its board only in the query.
    for text in (f"{host}{parts.path}", str(parts)):
        found = detect_embedded_ats(text)
        domains = _ATS_DOMAINS.get(found[0], ()) if found else ()
        if any(host == domain or host.endswith(f".{domain}") for domain in domains):
            return found
    return None


def on_ats_host(url: str | None) -> bool:
    return ats_board(url) is not None


def _oracle_page(text: str) -> Found | None:
    # An Oracle site's own page says which board it is, whatever else it links to; the
    # addresses on it may use the site's name where the board has its number.
    if "oraclecloud.com" not in text.casefold():
        return None
    own = oracle.page_slug(text)
    return (AtsProvider.ORACLE, own) if own else None


def _most_linked(text: str) -> Found | None:
    hits: Counter[Found] = Counter()
    for provider, pattern in _EMBEDS:
        for match in pattern.findall(text):
            slug = match.rstrip(".")
            if slug.casefold() not in _NOT_SLUGS:
                hits[(provider, slug)] += 1
    for pattern in _WORKDAY:
        for tenant, instance, site in pattern.findall(text):
            if site.casefold() not in _NOT_SLUGS:
                hits[(AtsProvider.WORKDAY, f"{tenant}|{instance}|{site}")] += 1
    for instance, tenant, site in _WORKDAY_SITE.findall(text):
        hits[(AtsProvider.WORKDAY, f"{tenant}|{instance}|{site}")] += 1
    for label in _ICIMS.findall(text):
        if not icims.is_vendor_label(label.casefold()):
            hits[(AtsProvider.ICIMS, label.casefold())] += 1
    if "taleo.net" in text:
        # Employers often link only to the sign-in, which carries the section's address
        # percent-encoded in its query.
        for tenant, section in _TALEO.findall(unquote(text)):
            if slug := taleo.slug_for(tenant, section):
                hits[(AtsProvider.TALEO, slug)] += 1
    hits.update(_oracle_sites(text))
    return hits.most_common(1)[0][0] if hits else None


def _oracle_sites(text: str) -> list[Found]:
    if "oraclecloud.com" not in text.casefold():
        return []
    # Like Taleo's, the address may sit percent-encoded inside another link.
    slugs = (oracle.slug_for(host, site) for host, site in _ORACLE.findall(unquote(text)))
    return [(AtsProvider.ORACLE, slug) for slug in slugs if slug]


def detect_page_ats(url: str, html: str) -> Found | None:
    rmk, embedded = _page_boards(url, html)
    return rmk or embedded


def _page_boards(url: str, html: str) -> tuple[Found | None, Found | None]:
    # A SuccessFactors career site is on the employer's own host, so the page that was read is
    # the board; nothing in its text names it.
    host = successfactors.site_host(url, html)
    rmk = (AtsProvider.SUCCESSFACTORS, host) if host else None
    return rmk, detect_embedded_ats(f"{url}\n{html}")


# Links on the same site that may lead to the listings, job searches first.
def career_links(html: str, base_url: str) -> list[str]:
    base = httpx.URL(base_url)
    site = ".".join(base.host.split(".")[-2:])
    ranked: list[tuple[int, str]] = []
    for anchor in LexborHTMLParser(html).css("a[href]"):
        text = " ".join(anchor.text(deep=True).split())
        try:
            url = httpx.URL(urljoin(base_url, anchor.attributes.get("href") or ""))
        except httpx.InvalidURL:
            continue
        if url.scheme not in ("http", "https") or is_blocked_host(url.host):
            continue
        if url.host != site and not url.host.endswith(f".{site}"):
            continue
        if not (_CAREER_LINK.search(text) or _CAREER_LINK.search(url.path.replace("-", " "))):
            continue
        rank = 0 if _SEARCH_LINK.search(f"{text} {url.path}") else 1
        ranked.append((rank, str(url.copy_with(fragment=None))))
    ranked.sort(key=lambda pair: pair[0])
    here = base_url.rstrip("/")
    return [u for u in dict.fromkeys(u for _, u in ranked) if u.rstrip("/") != here]
