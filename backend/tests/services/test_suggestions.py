from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from teky.config import REPO_ROOT, Settings
from teky.db.models import Application, Contact, OutreachDraft
from teky.domain.applications import ApplicationStatus
from teky.domain.enums import ContactKind, EmailStatus, OutreachChannel
from teky.domain.outreach import OutreachKind, OutreachStatus
from teky.network.roles import Tier
from teky.services.suggestions import due_for_suggestions, pick_contacts, suggested_kind
from teky.worker import applications as application_jobs
from teky.worker import main
from tests.factories import make_application, make_job
from tests.fakes import FakeQueue
from tests.resume.samples import small_master, write_master


def person(**fields: object) -> Contact:
    base: dict[str, object] = {
        "full_name": "Ada Lovelace",
        "kind": ContactKind.RECRUITER,
        "email": "ada@acme.dev",
        "email_status": EmailStatus.UNVERIFIED,
        "source": "team_page",
        "confidence": 0.8,
    }
    return Contact(**(base | fields))


@pytest.mark.parametrize(
    ("fields", "kind"),
    [
        ({}, OutreachKind.RECRUITER_EMAIL),
        ({"kind": ContactKind.ENGINEER}, OutreachKind.HIRING_MANAGER_EMAIL),
        ({"kind": ContactKind.ALUMNI}, OutreachKind.ALUMNI_EMAIL),
        ({"email_status": EmailStatus.INVALID}, None),
        (
            {"email_status": EmailStatus.INVALID, "linkedin_url": "https://linkedin.com/in/a"},
            OutreachKind.LINKEDIN_CONNECTION_NOTE,
        ),
        ({"kind": ContactKind.OTHER}, None),
    ],
)
def test_the_suggested_kind_fits_the_person(fields: dict[str, object], kind: object) -> None:
    assert suggested_kind(person(**fields)) == kind


@pytest.mark.db
async def test_people_already_written_to_or_who_replied_are_skipped(db: AsyncSession) -> None:
    job = await make_job(db, company="Acme Pick")
    written, replied, unreachable, first, second, third = (
        person(company_id=job.company_id, full_name=f"Person {n}", **extra)
        for n, extra in (
            ("Alpha", {}),
            ("Bravo", {"replied_at": datetime.now(UTC)}),
            ("Charlie", {"email": None}),
            ("Delta", {}),
            ("Echo", {}),
            ("Foxtrot", {}),
        )
    )
    db.add_all([written, replied, unreachable, first, second, third])
    await db.flush()
    db.add(
        OutreachDraft(
            contact_id=written.id,
            channel=OutreachChannel.EMAIL,
            status=OutreachStatus.SENT,
            body="hi",
        )
    )
    await db.flush()
    tier = Tier(1, "recruiter")
    everyone = [written, replied, unreachable, first, second, third]

    picks = await pick_contacts(db, [(c, tier) for c in everyone])

    assert [c.full_name for c, _ in picks] == ["Person Delta", "Person Echo"]


@pytest.mark.db
async def test_only_recent_applications_get_suggestions(db: AsyncSession) -> None:
    app = await make_application(db, status=ApplicationStatus.SUBMITTED)
    old = await make_application(db, status=ApplicationStatus.SUBMITTED)
    tailored = await make_application(db, status=ApplicationStatus.TAILORED)
    # Recorded today from a confirmation email that is a month old.
    imported = await make_application(db, status=ApplicationStatus.SUBMITTED)
    imported.submitted_at = datetime.now(UTC) - timedelta(days=30)
    await db.flush()
    await db.execute(
        update(Application)
        .where(Application.id == old.id)
        .values(updated_at=datetime.now(UTC) - timedelta(days=30))
    )

    due = await due_for_suggestions(db)

    assert app.id in due
    assert old.id not in due
    assert tailored.id not in due
    assert imported.id not in due


@pytest.mark.db
async def test_the_sweep_leaves_suggestions_alone_when_turned_off(
    db: AsyncSession, settings: Settings, tmp_path: Path
) -> None:
    app = await make_application(db, status=ApplicationStatus.APPROVED)
    prefs = tmp_path / "preferences.yaml"
    example = (REPO_ROOT / "preferences.example.yaml").read_text()
    prefs.write_text(example.replace("auto_suggest: true", "auto_suggest: false"))
    queue = FakeQueue()
    ctx = {
        "settings": settings.model_copy(update={"preferences_path": prefs}),
        "redis": queue,
        "sessionmaker": async_sessionmaker(
            bind=db.bind, expire_on_commit=False, join_transaction_mode="create_savepoint"
        ),
    }

    counts = await application_jobs.sweep_applications(ctx)

    assert counts["suggest"] == 0
    assert f"suggest:{app.id}" not in queue.jobs
    await db.refresh(app)
    assert app.outreach_suggested_at is None


@pytest.mark.db
async def test_the_sweep_suggests_nothing_when_outreach_is_off(
    db: AsyncSession, settings: Settings, tmp_path: Path
) -> None:
    app = await make_application(db, status=ApplicationStatus.APPROVED)
    queue = FakeQueue()
    ctx = {
        "settings": settings.model_copy(
            update={
                "outreach_enabled": False,
                "preferences_path": REPO_ROOT / "preferences.example.yaml",
                "resume_path": write_master(tmp_path / "master.yaml", small_master()),
            }
        ),
        "redis": queue,
        "sessionmaker": async_sessionmaker(
            bind=db.bind, expire_on_commit=False, join_transaction_mode="create_savepoint"
        ),
    }

    counts = await application_jobs.sweep_applications(ctx)

    assert counts["suggest"] == 0
    assert f"suggest:{app.id}" not in queue.jobs
    await db.refresh(app)
    assert app.outreach_suggested_at is None


def test_suggesting_is_a_registered_task_that_outlasts_discovery() -> None:
    functions = {getattr(f, "name", None): f for f in main.WorkerSettings.functions}
    assert functions["suggest_outreach"].timeout_s > functions["discover_contacts"].timeout_s


@pytest.mark.db
async def test_the_sweep_holds_suggestions_until_there_is_a_master_resume(
    db: AsyncSession, settings: Settings, tmp_path: Path
) -> None:
    # The suggest job would skip without a master, and a marked application is never retried.
    app = await make_application(db, status=ApplicationStatus.APPROVED)
    queue = FakeQueue()
    ctx = {
        "settings": settings.model_copy(
            update={
                "preferences_path": REPO_ROOT / "preferences.example.yaml",
                "resume_path": tmp_path / "master.yaml",
            }
        ),
        "redis": queue,
        "sessionmaker": async_sessionmaker(
            bind=db.bind, expire_on_commit=False, join_transaction_mode="create_savepoint"
        ),
    }

    counts = await application_jobs.sweep_applications(ctx)

    assert counts["suggest"] == 0
    assert f"suggest:{app.id}" not in queue.jobs
    await db.refresh(app)
    assert app.outreach_suggested_at is None
