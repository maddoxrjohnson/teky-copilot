import asyncio
import uuid
from collections.abc import Awaitable, Callable

import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from teky.db.models import Application, Event, Job, ReviewItem
from teky.domain.applications import ApplicationStatus
from teky.domain.enums import ReviewStatus
from teky.domain.state import InvalidTransition
from teky.services.jobs import upsert_job_from_source
from teky.services.workflow import ReviewAlreadyResolved, resolve_review, transition_application
from tests.factories import make_application, posting

pytestmark = pytest.mark.db

type Sessions = async_sessionmaker[AsyncSession]
type Work = Callable[[AsyncSession], Awaitable[object]]


async def race(sessions: Sessions, *work: Work) -> list[object]:
    barrier = asyncio.Barrier(len(work))

    async def run(step: Work) -> object:
        async with sessions() as session, session.begin():
            # Every transaction is open before any starts work, so none can finish first.
            await session.execute(select(1))
            await barrier.wait()
            return await step(session)

    return await asyncio.gather(*(run(step) for step in work), return_exceptions=True)


async def seed_application(sessions: Sessions, status: ApplicationStatus) -> uuid.UUID:
    async with sessions() as session, session.begin():
        app = await make_application(session, status=status)
        return app.id


async def test_one_of_two_racing_transitions_wins(committed: Sessions) -> None:
    app_id = await seed_application(committed, ApplicationStatus.DISCOVERED)

    async def match(session: AsyncSession) -> object:
        app = await session.get_one(Application, app_id)
        return await transition_application(session, app, ApplicationStatus.MATCHED)

    results = await race(committed, match, match)

    assert sorted(type(r).__name__ for r in results) == ["Application", "InvalidTransition"]
    async with committed() as session:
        moves = await session.scalar(
            select(func.count()).where(Event.entity_id == app_id, Event.kind == "status_changed")
        )
    assert moves == 1


async def test_approval_racing_a_worker_transition_does_not_deadlock(committed: Sessions) -> None:
    app_id = await seed_application(committed, ApplicationStatus.TAILORED)
    async with committed() as session, session.begin():
        app = await session.get_one(Application, app_id)
        await transition_application(session, app, ApplicationStatus.PENDING_REVIEW)

    async def approve(session: AsyncSession) -> object:
        item = await session.scalar(select(ReviewItem).where(ReviewItem.subject_id == app_id))
        assert item is not None
        return await resolve_review(session, item, ReviewStatus.APPROVED)

    async def send_back(session: AsyncSession) -> object:
        app = await session.get_one(Application, app_id)
        return await transition_application(session, app, ApplicationStatus.TAILORED)

    results = await race(committed, approve, send_back)

    losers = [r for r in results if isinstance(r, BaseException)]
    assert len(losers) == 1
    assert isinstance(losers[0], InvalidTransition | ReviewAlreadyResolved)


async def test_racing_ingests_of_one_posting_make_one_job(committed: Sessions) -> None:
    async def ingest(session: AsyncSession) -> object:
        return await upsert_job_from_source(session, posting())

    results = await race(committed, ingest, ingest)

    assert not [r for r in results if isinstance(r, BaseException)]
    async with committed() as session:
        assert await session.scalar(select(func.count()).select_from(Job)) == 1
        discovered = await session.scalar(select(func.count()).where(Event.kind == "discovered"))
    assert discovered == 1
