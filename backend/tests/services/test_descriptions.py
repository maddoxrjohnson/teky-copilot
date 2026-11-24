from datetime import UTC, datetime

import pytest
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from teky.db.models import Application, Company, Job
from teky.domain.applications import ApplicationStatus
from teky.domain.enums import (
    ApplicationChannel,
    AtsProvider,
    DescriptionSource,
    EntityType,
    ReviewKind,
    ReviewStatus,
)
from teky.services.descriptions import (
    LEGACY_NO_DESCRIPTION,
    DescriptionRefused,
    DescriptionTooShort,
    clean_description,
    described,
    recheck_waiting,
    repair_platform_applications,
    set_description,
    waiting_for_description,
)
from teky.services.events import record_event
from teky.services.workflow import transition_application
from tests.factories import DESCRIPTION, events_for, make_application, make_job, reviews_for

pytestmark = pytest.mark.db


async def stuck_without_description(db: AsyncSession) -> Application:
    """What older versions left behind: a copilot application that failed to tailor."""
    made = await make_job(db, fit_score=0.8)
    made.fit_provisional = False
    app = await make_application(
        db, made, ApplicationStatus.MATCHED, channel=ApplicationChannel.COPILOT
    )
    await transition_application(
        db, app, ApplicationStatus.NEEDS_HUMAN, reason=LEGACY_NO_DESCRIPTION
    )
    return app


def test_cleaning_keeps_paragraphs_and_drops_the_padding() -> None:
    text = "  About the role\r\n\r\n\r\n\r\nYou   will\tship.  \n- Python\n\n\n"
    assert clean_description(text) == "About the role\n\nYou will ship.\n- Python"


async def test_a_description_marks_the_score_for_rescoring(db: AsyncSession) -> None:
    job = await make_job(db, fit_score=0.7)
    job.fit_provisional = True

    await set_description(db, job, DESCRIPTION, DescriptionSource.PASTED)

    assert (job.description, job.description_source) == (DESCRIPTION, DescriptionSource.PASTED)
    assert job.fit_provisional
    [event] = [e for e in await events_for(db, job.id) if e.kind == "description_added"]
    assert event.payload == {"source": "pasted", "chars": len(DESCRIPTION), "replaced": None}


async def test_a_teaser_is_not_a_description(db: AsyncSession) -> None:
    job = await make_job(db)
    with pytest.raises(DescriptionTooShort):
        await set_description(db, job, "Apply now! " * 5 + " " * 300, DescriptionSource.PASTED)


async def test_pasted_text_replaces_a_snippet(db: AsyncSession) -> None:
    job = await make_job(db, fit_score=0.7, description=DESCRIPTION)
    job.description_source = DescriptionSource.SNIPPET
    job.fit_provisional = True
    await db.flush()
    assert await db.scalar(select(Job.id).where(Job.id == job.id, waiting_for_description()))

    await set_description(
        db, job, DESCRIPTION + " More.", DescriptionSource.PASTED, only_if_missing=True
    )

    assert (job.description, job.description_source) == (
        DESCRIPTION + " More.",
        DescriptionSource.PASTED,
    )
    assert (
        await db.scalar(select(Job.id).where(Job.id == job.id, waiting_for_description())) is None
    )


async def test_a_job_with_an_application_keeps_its_description(db: AsyncSession) -> None:
    app = await make_application(db, status=ApplicationStatus.MATCHED)
    job = await db.get_one(Job, app.job_id)
    with pytest.raises(DescriptionRefused, match="already has application"):
        await set_description(db, job, DESCRIPTION, DescriptionSource.PASTED)


async def test_the_repair_withdraws_what_only_lacked_a_description(db: AsyncSession) -> None:
    stuck = await stuck_without_description(db)
    # Failed for another reason, or already tailored once: a person still has to look.
    other = await make_application(db, status=ApplicationStatus.TAILORED)
    await transition_application(db, other, ApplicationStatus.NEEDS_HUMAN, reason="captcha")
    tailored = await stuck_without_description(db)
    tailored.resume_version_id = other.resume_version_id
    await db.flush()

    assert await repair_platform_applications(db) == [stuck.id]

    await db.refresh(stuck)
    assert stuck.status is ApplicationStatus.WITHDRAWN
    [review] = await reviews_for(db, stuck.id)
    assert (review.kind, review.status) == (ReviewKind.NEEDS_HUMAN, ReviewStatus.DISMISSED)
    job = await db.get_one(Job, stuck.job_id)
    await db.refresh(job)
    assert job.fit_provisional
    assert "needs_description" in [e.kind for e in await events_for(db, job.id)]
    for untouched in (other, tailored):
        await db.refresh(untouched)
        assert untouched.status is ApplicationStatus.NEEDS_HUMAN

    # Idempotent: nothing is left to do the second time.
    assert await repair_platform_applications(db) == []
    statuses = await db.scalars(select(Application.status).where(Application.id == stuck.id))
    assert list(statuses) == [ApplicationStatus.WITHDRAWN]


async def test_a_repaired_job_takes_a_description_again(db: AsyncSession) -> None:
    stuck = await stuck_without_description(db)
    await repair_platform_applications(db)
    job = await db.get_one(Job, stuck.job_id)

    await set_description(db, job, DESCRIPTION, DescriptionSource.EXTENSION)

    assert job.description_source is DescriptionSource.EXTENSION


async def test_a_description_does_not_reopen_a_job_its_preferences_ruled_out(
    db: AsyncSession,
) -> None:
    job = await make_job(db, fit_score=0.0)
    record_event(db, EntityType.JOB, job.id, "fit_scored", {"score": 0.0, "rejected": "senior"})

    await set_description(db, job, DESCRIPTION, DescriptionSource.PASTED)

    assert job.description == DESCRIPTION
    assert not job.fit_provisional


async def test_a_description_from_the_ats_is_never_replaced(db: AsyncSession) -> None:
    job = await make_job(db, fit_score=0.7, description=DESCRIPTION)
    job.description_source = DescriptionSource.ATS
    await db.flush()
    with pytest.raises(DescriptionRefused, match="ATS"):
        await set_description(db, job, DESCRIPTION + " More.", DescriptionSource.PASTED)


async def test_filling_a_gap_checks_again_under_the_lock(db: AsyncSession) -> None:
    job = await make_job(db, fit_score=0.7)
    # Filled by another request after this one looked.
    await db.execute(update(Job).where(Job.id == job.id).values(description=DESCRIPTION))
    with pytest.raises(DescriptionRefused, match="already has a description"):
        await set_description(
            db, job, DESCRIPTION, DescriptionSource.EXTENSION, only_if_missing=True
        )


async def test_padding_does_not_make_a_short_text_described(db: AsyncSession) -> None:
    job = await make_job(db, fit_score=0.5, description="\n\n" + "x" * 190 + "\n\t\n")
    job.fit_provisional = True
    await db.flush()
    assert await db.scalar(select(Job.id).where(Job.id == job.id, described())) is None


async def test_recheck_looks_again_at_boards_teky_has_no_client_for(db: AsyncSession) -> None:
    checked = datetime(2026, 11, 1, tzinfo=UTC)
    companies: dict[AtsProvider, Company] = {}
    for provider in (AtsProvider.OTHER, AtsProvider.ICIMS):
        job = await make_job(db, company=f"Acme {provider.value}", fit_score=0.5)
        job.fit_provisional = True
        company = await db.get_one(Company, job.company_id)
        company.ats_provider, company.ats_slug = provider, "acme"
        company.ats_checked_at = checked
        companies[provider] = company
    await db.flush()

    assert await recheck_waiting(db) == (2, 1)
    for company in companies.values():
        await db.refresh(company)
    assert companies[AtsProvider.OTHER].ats_checked_at is None
    assert companies[AtsProvider.ICIMS].ats_checked_at == checked
