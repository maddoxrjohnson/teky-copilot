import re

import httpx

_LINKEDIN_PROFILE = re.compile(r"^/in/([A-Za-z0-9_%-]{2,100})/?$")
_GITHUB_RESERVED = frozenset(
    {"orgs", "about", "features", "pricing", "enterprise", "topics", "sponsors", "login", "join"}
)
_GITHUB_LOGIN = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9-]{0,38})$")
_EMAIL = re.compile(r"^[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}$")


def _url(href: str) -> httpx.URL | None:
    try:
        url = httpx.URL(href.strip())
    except httpx.InvalidURL:
        return None
    return url if url.scheme in ("http", "https") else None


def linkedin_profile_url(href: str) -> str | None:
    """A canonical LinkedIn profile URL, kept as data for the user; Teky never requests it."""
    url = _url(href)
    if url is None:
        return None
    host = url.host.lower()
    if host != "linkedin.com" and not host.endswith(".linkedin.com"):
        return None
    match = _LINKEDIN_PROFILE.match(url.path)
    return f"https://www.linkedin.com/in/{match.group(1)}" if match else None


def github_login_from_url(href: str) -> str | None:
    url = _url(href)
    if url is None or url.host.lower() not in ("github.com", "www.github.com"):
        return None
    segments = [s for s in url.path.split("/") if s]
    if len(segments) != 1 or segments[0].lower() in _GITHUB_RESERVED:
        return None
    return segments[0] if _GITHUB_LOGIN.match(segments[0]) else None


def email_from_mailto(href: str) -> str | None:
    if not href.lower().startswith("mailto:"):
        return None
    address = href[7:].split("?", 1)[0].strip().lower()
    return clean_email(address)


def clean_email(address: str | None) -> str | None:
    if not address:
        return None
    address = address.strip().lower()
    return address if _EMAIL.match(address) else None
