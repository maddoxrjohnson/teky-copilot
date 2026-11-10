from collections.abc import Awaitable, Callable
from dataclasses import dataclass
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
from teky.ats.base import AtsJob, Board, BoardListing
from teky.domain.enums import AtsProvider

Prober = Callable[[httpx.AsyncClient, str], Awaitable[Board | None]]
Lister = Callable[[httpx.AsyncClient, str], Awaitable[list[AtsJob]]]
BoardLister = Callable[[httpx.AsyncClient, str], Awaitable[BoardListing]]
Describer = Callable[[httpx.AsyncClient, AtsJob], Awaitable[AtsJob]]


class JobsFetcher(Protocol):
    def __call__(
        self, http: httpx.AsyncClient, slug: str, *, search: str | None = None
    ) -> Awaitable[list[AtsJob]]: ...


@dataclass(frozen=True)
class Client:
    probe: Prober
    jobs: JobsFetcher
    # Too big to list whole, so searched one title at a time.
    searched: bool = False
    # For the poller, which closes jobs a board stops listing. Searched boards have none.
    board: BoardLister | None = None
    # Only for boards whose listing leaves the description out.
    details: Describer | None = None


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
        greenhouse.probe, _listed(greenhouse.fetch_jobs), board=_whole(greenhouse.fetch_jobs)
    ),
    AtsProvider.LEVER: Client(
        lever.probe, _listed(lever.fetch_jobs), board=_whole(lever.fetch_board)
    ),
    AtsProvider.ASHBY: Client(
        ashby.probe, _listed(ashby.fetch_jobs), board=_whole(ashby.fetch_jobs)
    ),
    AtsProvider.SMARTRECRUITERS: Client(
        smartrecruiters.probe,
        _listed(smartrecruiters.fetch_jobs),
        board=smartrecruiters.fetch_board,
        details=smartrecruiters.fetch_details,
    ),
    AtsProvider.WORKDAY: Client(
        workday.probe, workday.fetch_jobs, searched=True, details=workday.fetch_details
    ),
    AtsProvider.ICIMS: Client(
        icims.probe, icims.fetch_jobs, searched=True, details=icims.fetch_details
    ),
    AtsProvider.SUCCESSFACTORS: Client(
        successfactors.probe,
        successfactors.fetch_jobs,
        searched=True,
        details=successfactors.fetch_details,
    ),
    AtsProvider.TALEO: Client(
        taleo.probe, taleo.fetch_jobs, searched=True, details=taleo.fetch_details
    ),
}

POLLED = tuple(CLIENTS)
# Workday can't be probed by name: a board's address also needs its wdN instance and site.
PROBES: dict[AtsProvider, Prober] = {
    provider: client.probe
    for provider, client in CLIENTS.items()
    if provider is not AtsProvider.WORKDAY
}
# Boards Teky has no client for yet, which count as no known board at all.
UNSUPPORTED = frozenset(AtsProvider).difference(CLIENTS)
# Boards too big to list whole, so they are searched one title at a time.
SEARCHED = frozenset(provider for provider, client in CLIENTS.items() if client.searched)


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
