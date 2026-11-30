import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from teky.apply.browser import artifacts_for
from teky.config import Settings
from teky.domain.applications import ApplicationStatus
from teky.services.applying.target import _target
from tests.factories import make_application, make_job

pytestmark = pytest.mark.db


async def test_a_practice_application_never_drafts_a_cover_letter(
    db: AsyncSession, settings: Settings
) -> None:
    app = await make_application(db, status=ApplicationStatus.TAILORED, resume=False, practice=True)

    target = await _target(db, app, settings)

    assert target.documents.drafts_dir is None


async def test_applications_for_one_job_share_the_cover_letter_drafts(
    db: AsyncSession, settings: Settings
) -> None:
    job = await make_job(db)
    practice = await make_application(
        db, job, ApplicationStatus.FAILED, resume=False, practice=True
    )
    real = await make_application(db, job, ApplicationStatus.TAILORED, resume=False)
    # One application per job is in flight at a time; the others here are finished.
    earlier = await make_application(db, job, ApplicationStatus.FAILED, resume=False)

    first = (await _target(db, real, settings)).documents.drafts_dir
    second = (await _target(db, earlier, settings)).documents.drafts_dir

    assert (await _target(db, practice, settings)).documents.drafts_dir is None
    assert first is not None
    assert first == second
    assert first != artifacts_for(settings.artifacts_dir, real.id)
    assert first.is_relative_to(settings.artifacts_dir)


async def test_the_configured_tectonic_reaches_the_documents(
    db: AsyncSession, settings: Settings
) -> None:
    app = await make_application(db, status=ApplicationStatus.TAILORED, resume=False)
    configured = settings.model_copy(
        update={"tectonic_bin": "/opt/tex/tectonic", "tectonic_timeout": 7.0}
    )

    documents = (await _target(db, app, configured)).documents

    assert (documents.tectonic_bin, documents.tectonic_timeout) == ("/opt/tex/tectonic", 7.0)
