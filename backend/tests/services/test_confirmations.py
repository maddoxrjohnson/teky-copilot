import uuid
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from teky.db.models import Application, Event
from teky.domain.applications import ApplicationStatus
from teky.domain.enums import ApplicationChannel, EntityType
from teky.ingest.message import MailMessage
from teky.services.confirmations import Waiting, confirm_by_email, confirmation_query
from tests.factories import events_for, make_application, make_job
from tests.ingest.samples import FakeMailbox

pytestmark = pytest.mark.db

CLICKED = datetime(2026, 10, 21, 2, 41, tzinfo=UTC)
NOW = CLICKED + timedelta(minutes=20)


@pytest.fixture
def sessions(db: AsyncSession) -> async_sessionmaker[AsyncSession]:
    return async_sessionmaker(
        bind=db.bind, expire_on_commit=False, join_transaction_mode="create_savepoint"
    )


def mail(
    subject: str,
    *,
    sender: str = "no-reply@ashbyhq.com",
    at: datetime = CLICKED + timedelta(minutes=4),
    text: str = "",
    gmail_id: str = "m1",
) -> MailMessage:
    return MailMessage(
        gmail_id=gmail_id,
        subject=subject,
        sender=sender,
        sender_name="",
        date=at,
        html=None,
        text=text,
    )


async def clicked(
    db: AsyncSession, company: str = "Runpod", title: str = "Software Engineer (Full-Stack)"
) -> Application:
    app = await make_application(
        db, await make_job(db, title, company=company), ApplicationStatus.NEEDS_HUMAN
    )
    app.applied_at = CLICKED
    await db.flush()
    return app


async def test_the_ats_email_marks_a_clicked_submit_as_in(
    db: AsyncSession, sessions: async_sessionmaker[AsyncSession]
) -> None:
    app = await clicked(db)
    mailbox = FakeMailbox(mail("Thanks for applying at Runpod!"))

    assert await confirm_by_email(sessions, mailbox, now=NOW) == [app.id]

    await db.refresh(app)
    assert app.status is ApplicationStatus.SUBMITTED
    assert app.submitted_at is not None
    [query] = mailbox.queries
    assert '"Runpod"' in query
    assert "from:(ashbyhq.com OR" in query
    assert f"after:{int((CLICKED - timedelta(minutes=10)).timestamp())}" in query
    [event] = [e for e in await events_for(db, app.id) if e.kind == "confirmed_by_email"]
    assert event.payload["subject"] == "Thanks for applying at Runpod!"


async def test_the_ats_email_marks_a_submit_stopped_at_a_captcha_as_in(
    db: AsyncSession, sessions: async_sessionmaker[AsyncSession]
) -> None:
    app = await make_application(
        db, await make_job(db, company="Runpod"), ApplicationStatus.CAPTCHA
    )
    app.applied_at = CLICKED
    await db.flush()
    mailbox = FakeMailbox(mail("Thanks for applying at Runpod!"))

    assert await confirm_by_email(sessions, mailbox, now=NOW) == [app.id]

    await db.refresh(app)
    assert app.status is ApplicationStatus.SUBMITTED


async def test_a_window_the_user_finished_is_confirmed_the_same_way(
    db: AsyncSession, sessions: async_sessionmaker[AsyncSession]
) -> None:
    app = await make_application(
        db, await make_job(db, company="Runpod"), ApplicationStatus.NEEDS_HUMAN
    )
    app.handed_off_at = CLICKED
    await db.flush()

    mailbox = FakeMailbox(mail("We've received your application", text="Thanks from Runpod."))
    assert await confirm_by_email(sessions, mailbox, now=NOW) == [app.id]


async def test_a_form_the_extension_filled_in_chrome_is_confirmed_too(
    db: AsyncSession, sessions: async_sessionmaker[AsyncSession]
) -> None:
    app = await make_application(
        db,
        await make_job(db, company="Agile Defense"),
        ApplicationStatus.APPROVED,
        channel=ApplicationChannel.COPILOT,
    )
    waiting = await make_application(
        db,
        await make_job(db, company="Quora"),
        ApplicationStatus.APPROVED,
        channel=ApplicationChannel.COPILOT,
    )
    db.add(
        Event(
            entity_type=EntityType.APPLICATION,
            entity_id=app.id,
            kind="copilot_filled",
            payload={},
            created_at=CLICKED,
        )
    )
    await db.flush()

    mailbox = FakeMailbox(
        mail("Agile Defense - thanks for applying!", sender="no-reply@hire.lever.co")
    )
    assert await confirm_by_email(sessions, mailbox, now=NOW) == [app.id]

    await db.refresh(app)
    assert app.status is ApplicationStatus.SUBMITTED
    assert app.applied_at == CLICKED + timedelta(minutes=4)
    # Never filled by the extension, so nothing to look up for it.
    assert len(mailbox.queries) == 1
    await db.refresh(waiting)
    assert waiting.status is ApplicationStatus.APPROVED


@pytest.mark.parametrize(
    "message",
    [
        # Another company's confirmation.
        mail("Thanks for applying at Quora!"),
        # Not a confirmation.
        mail("Your Runpod interview schedule"),
        # From before the click: an older application to the same company.
        mail("Thanks for applying at Runpod!", at=CLICKED - timedelta(days=1)),
    ],
)
async def test_mail_that_doesnt_confirm_this_submit_is_ignored(
    db: AsyncSession, sessions: async_sessionmaker[AsyncSession], message: MailMessage
) -> None:
    app = await clicked(db)
    assert await confirm_by_email(sessions, FakeMailbox(message), now=NOW) == []
    await db.refresh(app)
    assert app.status is ApplicationStatus.NEEDS_HUMAN


async def test_two_waiting_at_one_company_need_the_job_named(
    db: AsyncSession, sessions: async_sessionmaker[AsyncSession]
) -> None:
    backend = await clicked(db, title="Backend Engineer")
    await clicked(db, title="Frontend Engineer")

    vague = FakeMailbox(mail("Thanks for applying at Runpod!"))
    assert await confirm_by_email(sessions, vague, now=NOW) == []

    named = FakeMailbox(mail("Thanks for applying at Runpod!", text="Role: Backend Engineer"))
    assert await confirm_by_email(sessions, named, now=NOW) == [backend.id]


async def test_nothing_waiting_reads_no_mail(
    db: AsyncSession, sessions: async_sessionmaker[AsyncSession]
) -> None:
    await make_application(db, await make_job(db, company="Runpod"), ApplicationStatus.NEEDS_HUMAN)
    mailbox = FakeMailbox(mail("Thanks for applying at Runpod!"))
    assert await confirm_by_email(sessions, mailbox, now=NOW) == []
    assert mailbox.queries == []


def test_quotes_in_a_company_name_dont_break_the_query() -> None:
    waiting = Waiting(
        application_id=uuid.uuid4(),
        company='The "Best" Co',
        domain="best.example",
        title="Engineer",
        since=CLICKED,
    )
    assert '"The Best Co"' in confirmation_query(waiting)
    assert "best.example)" in confirmation_query(waiting)
