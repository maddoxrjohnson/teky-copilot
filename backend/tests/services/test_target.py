import uuid
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from teky.apply.browser import artifacts_for
from teky.apply.profile import load_profile
from teky.config import Settings
from teky.db.models import ResumeVersion
from teky.domain.applications import ApplicationStatus
from teky.domain.enums import JobSource
from teky.services.applying.target import _target
from teky.services.jobs import upsert_job_from_source
from tests.factories import make_application, make_job, posting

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


@pytest.mark.parametrize(
    ("source", "raw", "expected"),
    [
        (
            JobSource.ASHBY,
            {"location": "San Francisco", "secondaryLocations": [{"location": "New York"}]},
            "San Francisco; New York",
        ),
        (
            JobSource.LEVER,
            {"categories": {"location": "San Francisco", "allLocations": ["San Francisco", "NYC"]}},
            "San Francisco; NYC",
        ),
        (JobSource.ASHBY, {"location": "San Francisco", "secondaryLocations": []}, "San Francisco"),
        (
            JobSource.ASHBY,
            {
                "id": "8d1b4b0e-7c2a-4f3e-9b1a-1f2e3d4c5b6a",
                "title": "Machine Learning Engineer",
                "location": "San Francisco",
                "secondaryLocations": [
                    {
                        "location": "New York",
                        "address": {
                            "postalAddress": {
                                "addressLocality": "New York",
                                "addressRegion": "NY",
                                "addressCountry": "United States",
                            }
                        },
                    },
                    "Boston",
                    None,
                    7,
                    ["Denver"],
                ],
                "isRemote": False,
                "workplaceType": "OnSite",
                "address": {"postalAddress": {"addressCountry": "United States"}},
            },
            "San Francisco; New York",
        ),
        (
            JobSource.ASHBY,
            {"location": "San Francisco", "secondaryLocations": "New York"},
            "San Francisco",
        ),
        (
            JobSource.LEVER,
            {"categories": {"location": "San Francisco", "allLocations": "San Francisco"}},
            "San Francisco",
        ),
        (JobSource.LEVER, {"categories": "San Francisco"}, "San Francisco"),
    ],
)
async def test_the_job_location_lists_every_office_the_ats_names(
    db: AsyncSession, settings: Settings, source: JobSource, raw: dict[str, Any], expected: str
) -> None:
    unique = str(uuid.uuid4())
    job = await upsert_job_from_source(
        db,
        posting(
            source=source,
            location="San Francisco",
            external_id=unique,
            apply_url=f"https://jobs.ashbyhq.com/acme/{unique}",
            url=f"https://jobs.ashbyhq.com/acme/{unique}",
            raw=raw,
        ),
    )
    app = await make_application(db, job, ApplicationStatus.TAILORED, resume=False)

    assert (await _target(db, app, settings)).job.location == expected


@pytest.mark.parametrize(
    ("source", "raw"),
    [
        (JobSource.ASHBY, {"location": "Austin, TX", "secondaryLocations": []}),
        (JobSource.LEVER, {"categories": {"location": "Austin, TX"}}),
    ],
)
async def test_the_ats_primary_office_is_listed_even_without_other_offices(
    db: AsyncSession, settings: Settings, source: JobSource, raw: dict[str, Any]
) -> None:
    unique = str(uuid.uuid4())
    job = await upsert_job_from_source(
        db,
        posting(
            source=source,
            location="Remote",
            external_id=unique,
            apply_url=f"https://jobs.ashbyhq.com/acme/{unique}",
            url=f"https://jobs.ashbyhq.com/acme/{unique}",
            raw=raw,
        ),
    )
    app = await make_application(db, job, ApplicationStatus.TAILORED, resume=False)

    assert (await _target(db, app, settings)).job.location == "Remote; Austin, TX"


async def test_a_resume_stored_under_another_hosts_path_is_found_in_this_artifacts_dir(
    db: AsyncSession, settings: Settings
) -> None:
    app = await make_application(db, status=ApplicationStatus.TAILORED, resume=True)
    digest = uuid.uuid4().hex + uuid.uuid4().hex
    version = await db.get_one(ResumeVersion, app.resume_version_id)
    version.pdf_path = f"/elsewhere/var/artifacts/resumes/{digest}.pdf"
    here = settings.artifacts_dir / "resumes" / f"{digest}.pdf"
    here.parent.mkdir(parents=True, exist_ok=True)
    here.write_bytes(b"%PDF-1.4 tiny")

    resume = (await _target(db, app, settings)).documents.resume

    assert resume is not None
    assert resume.is_file()
    assert resume.read_bytes() == b"%PDF-1.4 tiny"
    assert resume.name == f"{load_profile(settings.profile_path).full_name} Resume.pdf"


@pytest.mark.parametrize("stored", ["../x.pdf", "/elsewhere/{digest}.pdf", "/elsewhere/../x.pdf"])
async def test_a_missing_resume_is_not_looked_up_outside_the_artifacts_dir(
    db: AsyncSession, settings: Settings, stored: str
) -> None:
    app = await make_application(db, status=ApplicationStatus.TAILORED, resume=True)
    stored = stored.format(digest=uuid.uuid4().hex)
    version = await db.get_one(ResumeVersion, app.resume_version_id)
    version.pdf_path = stored
    # A file of that name one level above the resumes folder must not be picked up.
    (settings.artifacts_dir / "x.pdf").write_bytes(b"%PDF-1.4 outside")

    resume = (await _target(db, app, settings)).documents.resume

    assert resume == Path(stored)
    assert not resume.is_file()
