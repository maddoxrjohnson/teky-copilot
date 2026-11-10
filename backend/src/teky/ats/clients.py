from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime
from typing import Protocol

import httpx

from teky.ats import (
    ashby,
    greenhouse,
    icims,
    lever,
    smartrecruiters,
    successfactors,
    taleo,
    workday,
)
from teky.ats.base import AtsJob, Board, BoardListing, Search
from teky.domain.enums import AtsProvider

Prober = Callable[[httpx.AsyncClient, str], Awaitable[Board | None]]
Lister = Callable[[httpx.AsyncClient, str], Awaitable[list[AtsJob]]]
BoardLister = Callable[[httpx.AsyncClient, str], Awaitable[BoardListing]]
Describer = Callable[[httpx.AsyncClient, AtsJob], Awaitable[AtsJob]]


class JobsFetcher(Protocol):
    def __call__(
        self, http: httpx.AsyncClient, slug: str, *, search: str | None = None
    ) -> Awaitable[list[AtsJob]]: ...


class _SiteSearch[S](Protocol):
    def __call__(
        self,
        http: httpx.AsyncClient,
        slug: str,
        *,
        search: str | None = None,
        site: S | None = None,
    ) -> Awaitable[Search]: ...


class _SiteDetails[S](Protocol):
    def __call__(
        self, http: httpx.AsyncClient, job: AtsJob, *, site: S | None = None
    ) -> Awaitable[AtsJob]: ...


# A searched board for the length of one poll.
@dataclass(frozen=True)
class Poll:
    search: Callable[[str, datetime], Awaitable[Search | workday.Search]]
    details: Callable[[AtsJob], Awaitable[AtsJob]]


PollStarter = Callable[[httpx.AsyncClient, str], Poll]


@dataclass(frozen=True)
class Client:
    probe: Prober
    jobs: JobsFetcher
    # Only for boards too big to list whole, which are searched one title at a time.
    poll: PollStarter | None = None
    # For the poller, which closes jobs a board stops listing. Searched boards have none.
    board: BoardLister | None = None
    # Only for boards whose listing leaves the description out.
    details: Describer | None = None
    # Whether a board's address can be guessed from the company's name alone.
    guessed: bool = False
    # Where the provider hosts its boards, for a web search limited to them.
    search_domains: tuple[str, ...] = ()


# One site per poll, so the board's robots.txt and sitemap are read once.
def _on_site[S](
    make: Callable[[httpx.AsyncClient, str], S],
    search: _SiteSearch[S],
    details: _SiteDetails[S],
) -> PollStarter:
    def start(http: httpx.AsyncClient, slug: str) -> Poll:
        site = make(http, slug)
        return Poll(
            lambda query, now: search(http, slug, search=query, site=site),
            lambda job: details(http, job, site=site),
        )

    return start


def _workday_poll(http: httpx.AsyncClient, slug: str) -> Poll:
    return Poll(
        lambda query, now: workday.search_jobs(http, slug, search=query, now=now),
        lambda job: workday.fetch_details(http, job),
    )


def _listed(fetch: Lister) -> JobsFetcher:
    async def jobs(
        http: httpx.AsyncClient, slug: str, *, search: str | None = None
    ) -> list[AtsJob]:
        return await fetch(http, slug)

    return jobs


def _whole(fetch: Lister) -> BoardLister:
    async def board(http: httpx.AsyncClient, slug: str) -> BoardListing:
        return BoardListing(await fetch(http, slug))

    return board


# Greenhouse, Lever and Ashby send the whole board in one response; SmartRecruiters pages and
# may stop short. In probe order.
CLIENTS: dict[AtsProvider, Client] = {
    AtsProvider.GREENHOUSE: Client(
        greenhouse.probe,
        _listed(greenhouse.fetch_jobs),
        board=_whole(greenhouse.fetch_jobs),
        guessed=True,
        search_domains=("boards.greenhouse.io", "job-boards.greenhouse.io"),
    ),
    AtsProvider.LEVER: Client(
        lever.probe,
        _listed(lever.fetch_jobs),
        board=_whole(lever.fetch_board),
        guessed=True,
        search_domains=("jobs.lever.co",),
    ),
    AtsProvider.ASHBY: Client(
        ashby.probe,
        _listed(ashby.fetch_jobs),
        board=_whole(ashby.fetch_jobs),
        guessed=True,
        search_domains=("jobs.ashbyhq.com",),
    ),
    AtsProvider.SMARTRECRUITERS: Client(
        smartrecruiters.probe,
        _listed(smartrecruiters.fetch_jobs),
        board=smartrecruiters.fetch_board,
        details=smartrecruiters.fetch_details,
        guessed=True,
        search_domains=("jobs.smartrecruiters.com",),
    ),
    AtsProvider.WORKDAY: Client(
        workday.probe,
        workday.fetch_jobs,
        poll=_workday_poll,
        details=workday.fetch_details,
        search_domains=("myworkdayjobs.com",),
    ),
    AtsProvider.ICIMS: Client(
        icims.probe,
        icims.fetch_jobs,
        poll=_on_site(icims.Site, icims.search_jobs, icims.fetch_details),
        details=icims.fetch_details,
        search_domains=("icims.com",),
    ),
    AtsProvider.SUCCESSFACTORS: Client(
        successfactors.probe,
        successfactors.fetch_jobs,
        poll=_on_site(
            successfactors.Site, successfactors.search_jobs, successfactors.fetch_details
        ),
        details=successfactors.fetch_details,
    ),
    AtsProvider.TALEO: Client(
        taleo.probe,
        taleo.fetch_jobs,
        poll=_on_site(taleo.Site, taleo.search_jobs, taleo.fetch_details),
        details=taleo.fetch_details,
        search_domains=("taleo.net",),
    ),
}

POLLED = tuple(CLIENTS)
# Every probe but Workday's, whose board address also needs its wdN instance and site.
PROBES: dict[AtsProvider, Prober] = {
    provider: client.probe
    for provider, client in CLIENTS.items()
    if provider is not AtsProvider.WORKDAY
}
# Boards Teky has no client for yet, which count as no known board at all.
UNSUPPORTED = frozenset(AtsProvider).difference(CLIENTS)
# Boards too big to list whole, so they are searched one title at a time.
SEARCHED = frozenset(provider for provider, client in CLIENTS.items() if client.poll)


async def fetch_jobs(
    http: httpx.AsyncClient, provider: AtsProvider, slug: str, *, search: str | None = None
) -> list[AtsJob]:
    client = CLIENTS.get(provider)
    if client is None:
        raise ValueError(f"no client for {provider.value} boards")
    return await client.jobs(http, slug, search=search)


async def fetch_board(http: httpx.AsyncClient, provider: AtsProvider, slug: str) -> BoardListing:
    client = CLIENTS.get(provider)
    if client is None or client.board is None:
        raise ValueError(f"{provider.value} boards can't be listed whole")
    return await client.board(http, slug)


async def with_description(http: httpx.AsyncClient, job: AtsJob) -> AtsJob:
    client = CLIENTS.get(job.provider)
    if job.description_text or client is None or client.details is None:
        return job
    return await client.details(http, job)
