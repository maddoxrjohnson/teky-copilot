import asyncio
from typing import Any

import httpx
import structlog
from rapidfuzz import fuzz

from teky.ats.discovery import slug_candidates
from teky.domain.enums import ContactKind
from teky.domain.jobs import normalize_company_name
from teky.network.candidates import ContactCandidate, Source, looks_like_name
from teky.network.links import clean_email
from teky.network.search import mentions

log = structlog.get_logger()

API = "https://api.github.com"
_TOP_REPOS = 5
_CONTRIBUTORS_PER_REPO = 10
_NAME_MATCH = 90
_SITE_MATCH = 85
# Where orgs park a blog or a profile; none of them is the company's own mail domain.
_PLATFORM_HOSTS = (
    "medium.com",
    "substack.com",
    "twitter.com",
    "x.com",
    "linktr.ee",
    "notion.site",
    "github.io",
    "github.com",
    "gitlab.io",
    "facebook.com",
    "instagram.com",
    "youtube.com",
    "linkedin.com",
    "wordpress.com",
    "blogspot.com",
    "tumblr.com",
    "dev.to",
    "hashnode.dev",
    "netlify.app",
    "vercel.app",
    "pages.dev",
    "herokuapp.com",
    "carrd.co",
    "about.me",
    "discord.gg",
    "discord.com",
    "bit.ly",
)


class GitHubLimited(Exception):
    pass


class GitHub:
    def __init__(self, http: httpx.AsyncClient, token: str | None) -> None:
        self.http = http
        self.headers = {
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
        }
        if token:
            self.headers["Authorization"] = f"Bearer {token}"

    async def get(self, path: str, **params: Any) -> Any:
        response = await self.http.get(f"{API}{path}", params=params, headers=self.headers)
        if response.status_code == 404:
            return None
        if (
            response.status_code in (403, 429)
            and response.headers.get("x-ratelimit-remaining") == "0"
        ):
            raise GitHubLimited(path)
        response.raise_for_status()
        return response.json()


def _host(url: str | None) -> str | None:
    if not url:
        return None
    try:
        parsed = httpx.URL(url if "//" in url else f"https://{url}")
    except httpx.InvalidURL:
        return None
    return parsed.host.lower().removeprefix("www.") or None


def _same_company(theirs: str | None, company_name: str, org_login: str) -> bool:
    if not theirs:
        return False
    if theirs.strip().lstrip("@").casefold() == org_login.casefold():
        return True
    ours = normalize_company_name(company_name)
    return fuzz.token_sort_ratio(ours, normalize_company_name(theirs.lstrip("@"))) >= _NAME_MATCH


def _registrable_label(host: str) -> str:
    parts = host.split(".")
    # acme.co.uk is acme's, not co's.
    if len(parts) >= 3 and len(parts[-1]) == 2 and len(parts[-2]) <= 3:
        return parts[-3]
    return parts[-2] if len(parts) >= 2 else parts[0]


def org_site(blog: str | None, company_name: str, login: str) -> str | None:
    # The site becomes the domain addresses are guessed on, so it has to be the company's own.
    host = _host(blog)
    if host is None or any(host == p or host.endswith(f".{p}") for p in _PLATFORM_HOSTS):
        return None
    label = _registrable_label(host)
    name = normalize_company_name(company_name).replace(" ", "")
    if len(label) < 3 or not name:
        return None
    if label == login.casefold() or label in name or name in label:
        return host
    return host if fuzz.ratio(label, name) >= _SITE_MATCH else None


async def find_org(gh: GitHub, company_name: str, domain: str | None) -> dict[str, Any] | None:
    guesses = slug_candidates(company_name)
    if domain:
        guesses.insert(0, domain.split(".")[0])
    for login in dict.fromkeys(guesses):
        org = await gh.get(f"/orgs/{login}")
        if not org:
            continue
        # A name match alone is too weak when the org's site points somewhere else.
        blog = _host(org.get("blog"))
        if domain and blog:
            if blog == domain or blog.endswith(f".{domain}"):
                return dict(org)
            continue
        if _same_company(org.get("name") or org.get("login"), company_name, login):
            return dict(org)
    return None


async def from_github(
    http: httpx.AsyncClient,
    company_name: str,
    domain: str | None,
    *,
    token: str | None,
    max_users: int,
    school: str | None = None,
) -> tuple[list[ContactCandidate], str | None]:
    gh = GitHub(http, token)
    try:
        org = await find_org(gh, company_name, domain)
        if org is None:
            return [], None
        people = await _people(gh, company_name, org["login"], max_users, school)
        return people, org_site(org.get("blog"), company_name, org["login"])
    except GitHubLimited as exc:
        log.info("contacts.github_rate_limited", path=str(exc))
        return [], None


async def _people(
    gh: GitHub, company_name: str, login: str, max_users: int, school: str | None = None
) -> list[ContactCandidate]:
    members = [m["login"] for m in await gh.get(f"/orgs/{login}/members", per_page=50) or []]
    repos = await gh.get(f"/orgs/{login}/repos", sort="pushed", per_page=30) or []
    top = sorted(
        (r for r in repos if not r.get("fork") and not r.get("archived")),
        key=lambda r: r.get("stargazers_count", 0),
        reverse=True,
    )[:_TOP_REPOS]
    contributors: list[str] = []
    for repo in top:
        rows = await gh.get(
            f"/repos/{login}/{repo['name']}/contributors", per_page=_CONTRIBUTORS_PER_REPO
        )
        contributors += [r["login"] for r in rows or [] if r.get("type") == "User"]

    member_set = set(members)
    logins = list(dict.fromkeys(members + contributors))[:max_users]
    profiles = await asyncio.gather(*(gh.get(f"/users/{user}") for user in logins))
    found = []
    for profile in profiles:
        if not profile or profile.get("type") != "User":
            continue
        is_member = profile["login"] in member_set
        # Anyone can send a pull request; only contributors who say they work there count.
        if not is_member and not _same_company(profile.get("company"), company_name, login):
            continue
        name = " ".join((profile.get("name") or "").split())
        if not looks_like_name(name):
            continue
        found.append(
            ContactCandidate(
                full_name=name,
                source=Source.GITHUB,
                confidence=0.8 if is_member else 0.65,
                source_url=profile.get("html_url"),
                github_login=profile["login"],
                # Only what the user chose to publish on their profile.
                email=clean_email(profile.get("email")),
                kind_hint=ContactKind.ENGINEER,
                alumni=bool(school) and mentions(profile.get("bio") or "", school or ""),
            )
        )
    log.info("contacts.github", org=login, people=len(found))
    return found
