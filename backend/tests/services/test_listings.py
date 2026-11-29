import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from teky.db.models import Job
from teky.domain.applications import ApplicationStatus
from teky.domain.enums import ApplicationChannel, AtsProvider, EntityType
from teky.services.events import record_event
from teky.services.listings import (
    APPLY_PAGE_CHECKED,
    APPLY_PAGE_LINKED,
    ATS_RATE_LIMITED,
    LINK_WINDOW,
    SENT,
    ApplyKind,
    _hand_to_teky,
    apply_requested,
    carry_request,
    move_to_ats,
    pending_requests,
    rate_limit_retry_due,
    relink_due,
)
from teky.services.workflow import transition_application
from tests.factories import DESCRIPTION, make_application, make_job

pytestmark = pytest.mark.db


async def scored(db: AsyncSession, score: float = 0.2, *, ats: bool = False) -> Job:
    job = await make_job(db, fit_score=score, description=DESCRIPTION)
    if ats:
        job.ats_provider, job.ats_job_id = AtsProvider.GREENHOUSE, f"gh-{job.id.hex[:8]}"
    await db.flush()
    return job


def asked(db: AsyncSession, job: Job, apply: ApplyKind | None = None) -> dict[str, Any]:
    payload = {"apply": apply}
    record_event(db, EntityType.JOB, job.id, SENT, payload)
    return payload


async def pending(db: AsyncSession) -> list[uuid.UUID]:
    await db.flush()
    return [job_id for job_id, _ in await pending_requests(db)]


async def test_a_sent_job_waits_until_it_is_scored_with_its_description(db: AsyncSession) -> None:
    unscored = await make_job(db, "Unscored", description=DESCRIPTION)
    provisional = await scored(db)
    provisional.fit_provisional = True
    ready = await scored(db)
    for job in (unscored, provisional, ready):
        asked(db, job)

    assert await pending(db) == [ready.id]


async def test_an_application_since_the_send_answers_it(db: AsyncSession) -> None:
    job = await scored(db)
    asked(db, job)
    app = await make_application(db, job, ApplicationStatus.MATCHED)
    await transition_application(db, app, ApplicationStatus.WITHDRAWN)

    # Withdrawn, it frees the job, but Teky doesn't apply again on the same send.
    assert await pending(db) == []


async def test_a_practice_run_doesnt_answer_a_send(db: AsyncSession) -> None:
    job = await scored(db)
    asked(db, job)
    await make_application(db, job, ApplicationStatus.PENDING_REVIEW, practice=True)

    assert await pending(db) == [job.id]


async def test_easy_apply_stays_with_the_user_even_with_an_ats_listing(db: AsyncSession) -> None:
    easy, external = await scored(db, ats=True), await scored(db, ats=True)

    on_linkedin = await apply_requested(
        db, easy.id, asked(db, easy, ApplyKind.EASY_APPLY), min_fit_score=0.6
    )
    on_ats = await apply_requested(
        db, external.id, asked(db, external, ApplyKind.EXTERNAL), min_fit_score=0.6
    )

    assert on_linkedin is not None
    assert on_ats is not None
    assert (on_linkedin.channel, on_linkedin.status) == (
        ApplicationChannel.COPILOT,
        ApplicationStatus.MATCHED,
    )
    assert on_ats.channel is ApplicationChannel.ATS


async def test_an_external_apply_on_any_company_site_is_teky_s_to_fill(db: AsyncSession) -> None:
    # IBM's careers site runs on Avature, which Teky has no adapter or board lookup for.
    job = await scored(db)
    job.apply_url = "https://ibmglobal.avature.net/en_US/careers/JobDetail?jobId=133630"
    no_page = await scored(db)
    # Where the link the page gave was dropped, the job applies on its own listing.
    no_page.apply_url = "https://www.linkedin.com/jobs/view/4055555555/"

    on_site = await apply_requested(
        db, job.id, asked(db, job, ApplyKind.EXTERNAL), min_fit_score=0.6
    )
    # An external Apply that left no company page Teky may open stays with the user.
    on_board = await apply_requested(
        db, no_page.id, asked(db, no_page, ApplyKind.EXTERNAL), min_fit_score=0.6
    )

    assert on_site is not None
    assert on_board is not None
    assert on_site.channel is ApplicationChannel.ATS
    assert on_board.channel is ApplicationChannel.COPILOT


async def test_a_resent_smartrecruiters_listing_stays_with_the_copilot(db: AsyncSession) -> None:
    # DataDome turns Teky's browser away, so no send or later ATS match hands it to Teky.
    sr = "https://jobs.smartrecruiters.com/AcmeWidgets/744000099887766"
    fresh, early, review = await scored(db), await scored(db), await scored(db)
    for job in (fresh, early, review):
        job.apply_url = sr
    early_app = await make_application(
        db, early, ApplicationStatus.MATCHED, channel=ApplicationChannel.COPILOT
    )
    review_app = await make_application(
        db, review, ApplicationStatus.PENDING_REVIEW, channel=ApplicationChannel.COPILOT
    )

    created = await apply_requested(
        db, fresh.id, asked(db, fresh, ApplyKind.EXTERNAL), min_fit_score=0.6
    )
    await _hand_to_teky(db, review_app)

    assert created is not None
    assert created.channel is ApplicationChannel.COPILOT
    assert await move_to_ats(db, early) is None
    assert early_app.channel is ApplicationChannel.COPILOT
    assert review_app.channel is ApplicationChannel.COPILOT
    assert review_app.status is ApplicationStatus.PENDING_REVIEW


async def test_only_an_untailored_copilot_application_moves_to_the_ats(db: AsyncSession) -> None:
    early, tailored = await scored(db), await scored(db)
    moving = await make_application(
        db, early, ApplicationStatus.MATCHED, channel=ApplicationChannel.COPILOT
    )
    staying = await make_application(
        db, tailored, ApplicationStatus.PENDING_REVIEW, channel=ApplicationChannel.COPILOT
    )

    assert await move_to_ats(db, early) is moving
    assert moving.channel is ApplicationChannel.ATS
    assert await move_to_ats(db, tailored) is None
    assert staying.channel is ApplicationChannel.COPILOT


async def test_a_merged_job_keeps_the_send(db: AsyncSession) -> None:
    duplicate, keeper = await scored(db), await scored(db)
    asked(db, duplicate, ApplyKind.EXTERNAL)
    await db.flush()

    await carry_request(db, duplicate.id, keeper.id)

    assert keeper.id in await pending(db)


async def test_an_apply_page_checked_for_one_job_leaves_another_jobs_relink_due(
    db: AsyncSession,
) -> None:
    waiting, checked = await scored(db), await scored(db)
    record_event(db, EntityType.JOB, waiting.id, APPLY_PAGE_LINKED)
    record_event(db, EntityType.JOB, checked.id, APPLY_PAGE_LINKED)
    record_event(db, EntityType.JOB, checked.id, APPLY_PAGE_CHECKED)
    await db.flush()

    assert set(await db.scalars(select(Job.id).where(relink_due()))) == {waiting.id}


async def test_rate_limit_retry_due_ends_a_week_after_posting(db: AsyncSession) -> None:
    job = await scored(db)
    record_event(db, EntityType.JOB, job.id, ATS_RATE_LIMITED)
    await db.flush()
    now = datetime.now(UTC)

    assert set(await db.scalars(select(Job.id).where(rate_limit_retry_due(now)))) == {job.id}
    later = now + LINK_WINDOW + timedelta(days=1)
    assert set(await db.scalars(select(Job.id).where(rate_limit_retry_due(later)))) == set()
