from collections.abc import Awaitable, Callable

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

# Workday can't be probed by name: a board's address also needs its wdN instance and site.
PROBES: dict[AtsProvider, Prober] = {
    AtsProvider.GREENHOUSE: greenhouse.probe,
    AtsProvider.LEVER: lever.probe,
    AtsProvider.ASHBY: ashby.probe,
    AtsProvider.SMARTRECRUITERS: smartrecruiters.probe,
    AtsProvider.ICIMS: icims.probe,
    AtsProvider.SUCCESSFACTORS: successfactors.probe,
    AtsProvider.TALEO: taleo.probe,
}
# Boards Teky has no client for yet, which count as no known board at all.
UNSUPPORTED = frozenset({AtsProvider.OTHER, AtsProvider.ORACLE})
# Boards too big to list whole, so they are searched one title at a time.
SEARCHED = frozenset(
    {AtsProvider.WORKDAY, AtsProvider.ICIMS, AtsProvider.SUCCESSFACTORS, AtsProvider.TALEO}
)


async def fetch_jobs(  # noqa: PLR0911
    http: httpx.AsyncClient, provider: AtsProvider, slug: str, *, search: str | None = None
) -> list[AtsJob]:
    match provider:
        case AtsProvider.GREENHOUSE:
            return await greenhouse.fetch_jobs(http, slug)
        case AtsProvider.LEVER:
            return await lever.fetch_jobs(http, slug)
        case AtsProvider.ASHBY:
            return await ashby.fetch_jobs(http, slug)
        case AtsProvider.SMARTRECRUITERS:
            return await smartrecruiters.fetch_jobs(http, slug)
        case AtsProvider.WORKDAY:
            return await workday.fetch_jobs(http, slug, search=search)
        case AtsProvider.ICIMS:
            return await icims.fetch_jobs(http, slug, search=search)
        case AtsProvider.SUCCESSFACTORS:
            return await successfactors.fetch_jobs(http, slug, search=search)
        case AtsProvider.TALEO:
            return await taleo.fetch_jobs(http, slug, search=search)
        case AtsProvider.OTHER | AtsProvider.ORACLE:
            raise ValueError(f"no client for {provider.value} boards")


async def fetch_board(http: httpx.AsyncClient, provider: AtsProvider, slug: str) -> BoardListing:
    # For the poller, which closes jobs a board stops listing: Greenhouse, Lever and Ashby send
    # the whole board in one response, SmartRecruiters pages and may stop short. Workday, iCIMS,
    # SuccessFactors and Taleo have no whole-board listing; the poller runs title searches on
    # them.
    match provider:
        case AtsProvider.LEVER:
            return BoardListing(await lever.fetch_board(http, slug))
        case AtsProvider.SMARTRECRUITERS:
            return await smartrecruiters.fetch_board(http, slug)
        case AtsProvider.GREENHOUSE | AtsProvider.ASHBY:
            return BoardListing(await fetch_jobs(http, provider, slug))
        case (
            AtsProvider.WORKDAY
            | AtsProvider.ICIMS
            | AtsProvider.OTHER
            | AtsProvider.SUCCESSFACTORS
            | AtsProvider.TALEO
            | AtsProvider.ORACLE
        ):
            raise ValueError(f"{provider.value} boards can't be listed whole")


async def with_description(  # noqa: PLR0911
    http: httpx.AsyncClient, job: AtsJob
) -> AtsJob:
    if job.description_text:
        return job
    if job.provider is AtsProvider.SMARTRECRUITERS:
        return await smartrecruiters.fetch_details(http, job)
    if job.provider is AtsProvider.WORKDAY:
        return await workday.fetch_details(http, job)
    if job.provider is AtsProvider.ICIMS:
        return await icims.fetch_details(http, job)
    if job.provider is AtsProvider.SUCCESSFACTORS:
        return await successfactors.fetch_details(http, job)
    if job.provider is AtsProvider.TALEO:
        return await taleo.fetch_details(http, job)
    return job
