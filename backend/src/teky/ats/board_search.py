from collections.abc import Collection, Sequence
from time import monotonic

import httpx
import structlog

from teky.ats.base import Board
from teky.ats.clients import CLIENTS
from teky.ats.discovery import Found, detect_embedded_ats, probe_found
from teky.config import Settings, secret_value
from teky.http import is_blocked_host
from teky.network.brave import BraveBudget, SearchDeferred
from teky.network.search import result_urls

log = structlog.get_logger()

BOARD_DOMAINS = tuple(domain for client in CLIENTS.values() for domain in client.search_domains)


# Title by title, every domain for each, so a quota that runs out still covers every ATS for the
# first titles, which preferences list most wanted first. When the titles need more than `limit`
# queries, the first titles are searched whole every time and the rest take turns in the room
# left, so nothing past the limit is left out for good.
def board_queries(
    titles: Sequence[str],
    location: str | None = None,
    *,
    limit: int | None = None,
    turn: int = 0,
) -> list[str]:
    where = f' "{location.replace(chr(34), "")}"' if location else ""
    queries = [
        f'site:{domain} "{title.replace(chr(34), "")}"{where}'
        for title in dict.fromkeys(t.strip() for t in titles if t.strip())
        for domain in BOARD_DOMAINS
    ]
    if limit is None or len(queries) <= limit:
        return queries
    per_title = len(BOARD_DOMAINS)
    kept = limit // per_title * per_title
    # A limit of whole titles would leave no room, so the last of them joins the rotation.
    if kept == limit:
        kept = max(kept - per_title, 0)
    rest = queries[kept:]
    room = limit - kept
    start = turn * room % len(rest)
    return queries[:kept] + [rest[(start + i) % len(rest)] for i in range(room)]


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
    budget: BraveBudget | None,
    location: str | None = None,
    known: Collection[Found] = (),
    deadline: float | None = None,
    turn: int = 0,
) -> list[Board]:
    """Boards hiring for these titles, each confirmed to exist. Boards in `known` aren't probed.

    Past `deadline` (a monotonic time) no new query or probe starts, and what was found is returned.
    `turn` picks which of the queries past `limit` are run this time. The week's search budget
    can stop the queries sooner.
    """
    key = secret_value(settings.brave_api_key)
    if key is None:
        return []
    have = {_key(found) for found in known}
    # Addresses already asked about; one board can have several.
    seen = set(have)
    boards: list[Board] = []
    queries = board_queries(titles, location, limit=limit, turn=turn)
    for query in queries:
        if _past(deadline):
            log.info("board_search.deadline", boards=len(boards))
            break
        try:
            urls = await result_urls(http, key, query, budget=budget, kind="week")
        except SearchDeferred as exc:
            log.info("board_search.budget_spent", boards=len(boards), error=str(exc))
            break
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
            if board is None:
                continue
            # The address may have named the board another way than the board does.
            listed = _key((board.provider, board.slug))
            if listed not in have:
                have.add(listed)
                seen.add(listed)
                boards.append(board)
    log.info("board_search.done", queries=len(queries), boards=len(boards))
    return boards
