from collections.abc import Collection, Sequence
from time import monotonic

import httpx
import structlog

from teky.ats.base import Board
from teky.ats.discovery import Found, detect_embedded_ats, probe_found
from teky.config import Settings, secret_value
from teky.http import is_blocked_host
from teky.network.search import result_urls

log = structlog.get_logger()

BOARD_DOMAINS = (
    "boards.greenhouse.io",
    "job-boards.greenhouse.io",
    "jobs.lever.co",
    "jobs.ashbyhq.com",
    "jobs.smartrecruiters.com",
    "myworkdayjobs.com",
    "icims.com",
    "taleo.net",
)


# Title by title, every domain for each, so a quota that runs out still covers every ATS for the
# first titles, which preferences list most wanted first.
def board_queries(titles: Sequence[str], location: str | None = None) -> list[str]:
    where = f' "{location.replace(chr(34), "")}"' if location else ""
    return [
        f'site:{domain} "{title.replace(chr(34), "")}"{where}'
        for title in dict.fromkeys(t.strip() for t in titles if t.strip())
        for domain in BOARD_DOMAINS
    ]


def _key(found: Found) -> Found:
    return found[0], found[1].casefold()


def _past(deadline: float | None) -> bool:
    return deadline is not None and monotonic() > deadline


async def find_boards(
    http: httpx.AsyncClient,
    settings: Settings,
    titles: Sequence[str],
    *,
    limit: int,
    location: str | None = None,
    known: Collection[Found] = (),
    deadline: float | None = None,
) -> list[Board]:
    """Boards hiring for these titles, each confirmed to exist. Boards in `known` aren't probed.

    Past `deadline` (a monotonic time) no new query or probe starts, and what was found is returned.
    """
    key = secret_value(settings.brave_api_key)
    if key is None:
        return []
    seen = {_key(found) for found in known}
    boards: list[Board] = []
    queries = board_queries(titles, location)[:limit]
    for query in queries:
        if _past(deadline):
            log.info("board_search.deadline", boards=len(boards))
            break
        try:
            urls = await result_urls(http, key, query)
        except (httpx.HTTPError, ValueError) as exc:
            log.info("board_search.query_failed", query=query, error=str(exc))
            continue
        # Result URLs are only read for a board's address; none of them is opened.
        for url in urls:
            try:
                host = httpx.URL(url).host
            except httpx.InvalidURL:
                continue
            if is_blocked_host(host) or (found := detect_embedded_ats(url)) is None:
                continue
            if _key(found) in seen:
                continue
            if _past(deadline):
                break
            seen.add(_key(found))
            board = await probe_found(http, found)
            if board is not None:
                boards.append(board)
    log.info("board_search.done", queries=len(queries), boards=len(boards))
    return boards
