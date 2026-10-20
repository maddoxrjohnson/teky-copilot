from urllib.robotparser import RobotFileParser

import httpx
import structlog

from teky.http import BlockedHostError, is_blocked_host

log = structlog.get_logger()

ROBOTS_AGENT = "Teky"
# Team pages are small; anything bigger is a media file or an app bundle.
MAX_PAGE_BYTES = 2_000_000
MAX_REDIRECTS = 5
_DISALLOW_ALL = ["User-agent: *", "Disallow: /"]


# Web pages, not APIs, so robots.txt applies.
class PageFetcher:
    def __init__(self, http: httpx.AsyncClient) -> None:
        self.http = http
        self._robots: dict[str, RobotFileParser] = {}

    async def allowed(self, url: httpx.URL) -> bool:
        if url.scheme not in ("http", "https") or is_blocked_host(url.host):
            return False
        origin = f"{url.scheme}://{url.netloc.decode()}"
        robots = self._robots.get(origin)
        if robots is None:
            robots = await self._load_robots(origin)
            self._robots[origin] = robots
        return robots.can_fetch(ROBOTS_AGENT, str(url))

    async def _load_robots(self, origin: str) -> RobotFileParser:
        robots = RobotFileParser(f"{origin}/robots.txt")
        try:
            response = await self.http.get(f"{origin}/robots.txt")
        except (httpx.HTTPError, BlockedHostError) as exc:
            # Unreachable robots.txt means the site may be struggling; stay away, as crawlers do.
            log.info("contacts.robots_failed", origin=origin, error=str(exc))
            robots.parse(_DISALLOW_ALL)
            return robots
        if response.status_code in (401, 403) or response.status_code >= 500:
            robots.parse(_DISALLOW_ALL)
        elif response.status_code >= 400:
            robots.parse([])
        else:
            robots.parse(response.text.splitlines())
        return robots

    async def get(self, url: str | httpx.URL) -> httpx.Response | None:
        try:
            response = await self._follow(httpx.URL(url))
        except (httpx.HTTPError, httpx.InvalidURL, BlockedHostError) as exc:
            log.info("contacts.fetch_failed", url=str(url), error=str(exc))
            return None
        if response is None:
            return None
        content_type = response.headers.get("content-type", "")
        if (
            response.status_code != 200
            or "html" not in content_type
            or len(response.content) > MAX_PAGE_BYTES
        ):
            return None
        return response

    async def _follow(self, url: httpx.URL) -> httpx.Response | None:
        # Redirects are followed by hand so robots.txt is asked about every hop before it's
        # requested, not after the page is already fetched.
        for _ in range(MAX_REDIRECTS + 1):
            if not await self.allowed(url):
                log.info("contacts.fetch_skipped", url=str(url))
                return None
            response = await self.http.get(url, follow_redirects=False)
            location = response.headers.get("location")
            if not response.is_redirect or not location:
                return response
            url = url.join(location)
        log.info("contacts.too_many_redirects", url=str(url))
        return None
