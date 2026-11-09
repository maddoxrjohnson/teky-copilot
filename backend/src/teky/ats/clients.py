from collections.abc import Awaitable, Callable

import httpx

from teky.ats import ashby, greenhouse, lever, smartrecruiters, workday
from teky.ats.base import AtsJob, Board, BoardListing
from teky.domain.enums import AtsProvider

Prober = Callable[[httpx.AsyncClient, str], Awaitable[Board | None]]

# Workday can't be probed by name: a board's address also needs its wdN instance and site.
PROBES: dict[AtsProvider, Prober] = {
    AtsProvider.GREENHOUSE: greenhouse.probe,
    AtsProvider.LEVER: lever.probe,
    AtsProvider.ASHBY: ashby.probe,
    AtsProvider.SMARTRECRUITERS: smartrecruiters.probe,
}


async def fetch_jobs(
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
        case AtsProvider.OTHER:
            raise ValueError("no client for an unrecognised ATS")


async def fetch_board(http: httpx.AsyncClient, provider: AtsProvider, slug: str) -> BoardListing:
    # For the poller, which closes jobs a board stops listing: Greenhouse, Lever and Ashby send
    # the whole board in one response, SmartRecruiters pages and may stop short. Workday has no
    # whole-board listing; the poller runs title searches on it instead.
    match provider:
        case AtsProvider.LEVER:
            return BoardListing(await lever.fetch_board(http, slug))
        case AtsProvider.SMARTRECRUITERS:
            return await smartrecruiters.fetch_board(http, slug)
        case AtsProvider.GREENHOUSE | AtsProvider.ASHBY:
            return BoardListing(await fetch_jobs(http, provider, slug))
        case AtsProvider.WORKDAY | AtsProvider.OTHER:
            raise ValueError(f"{provider.value} boards can't be listed whole")


async def with_description(http: httpx.AsyncClient, job: AtsJob) -> AtsJob:
    if job.description_text:
        return job
    if job.provider is AtsProvider.SMARTRECRUITERS:
        return await smartrecruiters.fetch_details(http, job)
    if job.provider is AtsProvider.WORKDAY:
        return await workday.fetch_details(http, job)
    return job
