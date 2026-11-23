from datetime import UTC, datetime

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from teky.db.models import Application, JobRating
from teky.domain.applications import ApplicationStatus
from teky.domain.enums import RatingSource, RatingVerdict, ReviewKind, ReviewStatus
from teky.services.ratings import save_rating
from teky.services.workflow import resolve_review, transition_application
from tests.factories import make_application, make_job, reviews_for

pytestmark = pytest.mark.db


async def ratings(db: AsyncSession) -> list[JobRating]:
    rows = await db.scalars(select(JobRating).execution_options(populate_existing=True))
    return list(rows)


async def submit(db: AsyncSession, app: Application) -> None:
    await transition_application(db, app, ApplicationStatus.SUBMITTED)


async def reject_review(
    db: AsyncSession, app: Application, kind: ReviewKind, notes: str | None = None
) -> None:
    [item] = await reviews_for(db, app.id, ReviewStatus.PENDING)
    assert item.kind is kind
    await resolve_review(db, item, ReviewStatus.REJECTED, notes=notes)


async def test_a_real_submit_rates_the_job_yes(db: AsyncSession) -> None:
    app = await make_application(db, status=ApplicationStatus.SUBMITTING)

    await submit(db, app)

    [rating] = await ratings(db)
    assert rating.job_id == app.job_id
    assert (rating.verdict, rating.source) == (RatingVerdict.YES, RatingSource.APPLIED)
    assert rating.rated_at == app.submitted_at


async def test_a_practice_submit_never_rates(db: AsyncSession) -> None:
    app = await make_application(db, status=ApplicationStatus.SUBMITTING, practice=True)

    await submit(db, app)

    assert await ratings(db) == []


async def test_rejecting_an_application_review_rates_the_job_no(db: AsyncSession) -> None:
    app = await make_application(db, status=ApplicationStatus.TAILORED)
    await transition_application(db, app, ApplicationStatus.PENDING_REVIEW)

    await reject_review(db, app, ReviewKind.APPLICATION)

    [rating] = await ratings(db)
    assert rating.job_id == app.job_id
    assert (rating.verdict, rating.source) == (RatingVerdict.NO, RatingSource.DISMISSED)


async def test_rejecting_a_practice_review_never_rates(db: AsyncSession) -> None:
    app = await make_application(db, status=ApplicationStatus.TAILORED, practice=True)
    await transition_application(db, app, ApplicationStatus.PENDING_REVIEW)

    await reject_review(db, app, ReviewKind.APPLICATION)

    assert await ratings(db) == []


async def test_rejecting_a_needs_human_review_rates_the_job_no(db: AsyncSession) -> None:
    app = await make_application(db, status=ApplicationStatus.TAILORED)
    await transition_application(db, app, ApplicationStatus.NEEDS_HUMAN, reason="stuck")

    await reject_review(db, app, ReviewKind.NEEDS_HUMAN)

    assert app.status is ApplicationStatus.REJECTED
    [rating] = await ratings(db)
    assert rating.job_id == app.job_id
    assert (rating.verdict, rating.source) == (RatingVerdict.NO, RatingSource.DISMISSED)


async def test_the_reject_note_is_the_ratings_reason(db: AsyncSession) -> None:
    app = await make_application(db, status=ApplicationStatus.TAILORED)
    await transition_application(db, app, ApplicationStatus.PENDING_REVIEW)

    await reject_review(db, app, ReviewKind.APPLICATION, notes="  too senior  ")

    [rating] = await ratings(db)
    assert rating.reason == "too senior"


async def test_rejecting_a_needs_human_review_after_submit_keeps_the_yes(
    db: AsyncSession,
) -> None:
    job = await make_job(db)
    first = await make_application(db, job, ApplicationStatus.SUBMITTING)
    await submit(db, first)
    second = await make_application(db, job, ApplicationStatus.TAILORED)
    await transition_application(db, second, ApplicationStatus.NEEDS_HUMAN, reason="stuck")

    await reject_review(db, second, ReviewKind.NEEDS_HUMAN, notes="not for me")

    [rating] = await ratings(db)
    assert (rating.verdict, rating.source) == (RatingVerdict.YES, RatingSource.APPLIED)


async def test_withdrawing_never_rates(db: AsyncSession) -> None:
    app = await make_application(db, status=ApplicationStatus.NEEDS_HUMAN)

    await transition_application(db, app, ApplicationStatus.WITHDRAWN)

    assert await ratings(db) == []


async def test_withdrawing_after_submit_keeps_the_yes(db: AsyncSession) -> None:
    app = await make_application(db, status=ApplicationStatus.SUBMITTING)
    await submit(db, app)

    await transition_application(db, app, ApplicationStatus.WITHDRAWN)

    [rating] = await ratings(db)
    assert (rating.verdict, rating.source) == (RatingVerdict.YES, RatingSource.APPLIED)


async def test_a_manual_rating_wins_over_submit_and_reject(db: AsyncSession) -> None:
    job = await make_job(db)
    await save_rating(
        db,
        job.id,
        verdict=RatingVerdict.MAYBE,
        reason="not sure",
        source=RatingSource.MANUAL,
        now=datetime(2026, 11, 1, tzinfo=UTC),
    )
    submitted = await make_application(db, job, ApplicationStatus.SUBMITTING)
    await submit(db, submitted)
    other = await make_application(db, job, ApplicationStatus.TAILORED)
    await transition_application(db, other, ApplicationStatus.PENDING_REVIEW)
    await reject_review(db, other, ReviewKind.APPLICATION)

    [rating] = await ratings(db)
    assert (rating.verdict, rating.source) == (RatingVerdict.MAYBE, RatingSource.MANUAL)
    assert rating.reason == "not sure"


async def test_a_reject_on_another_application_keeps_the_yes(db: AsyncSession) -> None:
    job = await make_job(db)
    first = await make_application(db, job, ApplicationStatus.SUBMITTING)
    await submit(db, first)
    second = await make_application(db, job, ApplicationStatus.TAILORED)
    await transition_application(db, second, ApplicationStatus.PENDING_REVIEW)

    await reject_review(db, second, ReviewKind.APPLICATION)

    [rating] = await ratings(db)
    assert (rating.verdict, rating.source) == (RatingVerdict.YES, RatingSource.APPLIED)


async def test_applying_after_a_reject_turns_the_no_into_a_yes(db: AsyncSession) -> None:
    job = await make_job(db)
    first = await make_application(db, job, ApplicationStatus.TAILORED)
    await transition_application(db, first, ApplicationStatus.PENDING_REVIEW)
    await reject_review(db, first, ReviewKind.APPLICATION)
    second = await make_application(db, job, ApplicationStatus.SUBMITTING)

    await submit(db, second)

    [rating] = await ratings(db)
    assert (rating.verdict, rating.source) == (RatingVerdict.YES, RatingSource.APPLIED)
