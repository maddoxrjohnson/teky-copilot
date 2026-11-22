from collections.abc import Sequence
from datetime import datetime
from typing import NamedTuple

import structlog
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from teky.db.models import Company
from teky.domain.enums import AtsProvider
from teky.domain.jobs import normalize_company_name
from teky.services.jobs import upsert_company

log = structlog.get_logger()

LIST_SOURCE = "company_list"


class ListedFirm(NamedTuple):
    name: str
    provider: AtsProvider
    slug: str


# Each board was checked against the public board API on 2026-11-22. A firm with no verified
# Greenhouse, Lever, Ashby or SmartRecruiters board is left out and never guessed, and the list
# never goes through name discovery: a wrong guess would watch some other company's board.
COMPANY_LISTS: dict[str, tuple[ListedFirm, ...]] = {
    "implementation_partners": (ListedFirm("Point B", AtsProvider.LEVER, "pointb"),),
}


def companies_from_lists(names: Sequence[str]) -> list[ListedFirm]:
    out: dict[tuple[AtsProvider, str], ListedFirm] = {}
    for name in names:
        firms = COMPANY_LISTS.get(name)
        if firms is None:
            log.warning("company_list.unknown", list=name)
            continue
        for firm in firms:
            out.setdefault((firm.provider, firm.slug.lower()), firm)
    return list(out.values())


async def sync_company_lists(
    session: AsyncSession,
    firms: Sequence[ListedFirm],
    *,
    keep: Sequence[str],
    max_failures: int,
    now: datetime,
) -> int:
    """Watch the listed firms' boards and unwatch list firms that are no longer listed; returns
    how many firms were newly watched. Makes no HTTP calls."""
    added = 0
    for firm in firms:
        company = await session.scalar(
            select(Company).where(
                Company.ats_provider == firm.provider,
                func.lower(Company.ats_slug) == firm.slug.lower(),
            )
        )
        if company is None:
            company = await session.scalar(
                select(Company).where(Company.normalized_name == normalize_company_name(firm.name))
            )
        # A user, search, discovered or aggregator decision about this company wins.
        if company is not None and company.watch_source not in (None, LIST_SOURCE):
            continue
        # Board polling gave up on this board; re-watching it in the UI resets the failures.
        if (
            company is not None
            and company.watch_source == LIST_SOURCE
            and not company.watched
            and company.board_poll_failures >= max_failures
        ):
            continue
        if company is None:
            company = await upsert_company(session, firm.name)
        if not (company.watched and company.watch_source == LIST_SOURCE):
            added += 1
        company.ats_provider = firm.provider
        company.ats_slug = firm.slug
        company.ats_checked_at = now
        company.watched = True
        company.watch_source = LIST_SOURCE
    # watch_source stays LIST_SOURCE once unwatched, so linking and discovery don't reclaim it
    # and turning the list back on watches it again.
    listed = {(firm.provider, firm.slug.lower()) for firm in firms}
    kept = {normalize_company_name(name) for name in keep}
    stale = await session.scalars(
        select(Company).where(Company.watch_source == LIST_SOURCE, Company.watched.is_(True))
    )
    for company in stale:
        board = (company.ats_provider, (company.ats_slug or "").lower())
        if board not in listed and company.normalized_name not in kept:
            company.watched = False
    return added
