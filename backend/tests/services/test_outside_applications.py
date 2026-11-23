from datetime import UTC, date, datetime, timedelta

import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from teky.config import Settings
from teky.db.models import Application, Contact, IngestedEmail, Job, JobRating, JobSourceRecord
from teky.domain.applications import ApplicationOutcome, ApplicationStatus, InterviewKind
from teky.domain.enums import (
    ApplicationChannel,
    ContactKind,
    EmailStatus,
    JobSource,
    RatingSource,
    RatingVerdict,
)
from teky.ingest.message import MailMessage
from teky.llm.base import LLMUnavailable
from teky.llm.fake import FakeLLM
from teky.services import outside_applications
from teky.services.jobs import upsert_company
from teky.services.outside_applications import (
    MAX_READ_ATTEMPTS,
    ApplicationEmail,
    import_from_email,
    outside_query,
)
from teky.services.workflow import InterviewEmail, record_interview, record_outcome
from tests.factories import events_for, make_application, make_job
from tests.ingest.samples import FakeMailbox

pytestmark = pytest.mark.db

SENT = datetime(2026, 10, 1, 15, 30, tzinfo=UTC)
NOW = SENT + timedelta(days=20)
TITLE = "Software Engineer, Early Career"


@pytest.fixture
def sessions(db: AsyncSession) -> async_sessionmaker[AsyncSession]:
    return async_sessionmaker(
        bind=db.bind, expire_on_commit=False, join_transaction_mode="create_savepoint"
    )


def mail(
    subject: str = "Thank you for applying to Affirm",
    *,
    text: str = f"Hi, thanks for applying for the {TITLE} role at Affirm. We'll be in touch.",
    sender: str = "no-reply@us.greenhouse-mail.io",
    gmail_id: str = "g1",
    at: datetime = SENT,
    sender_name: str = "Affirm Recruiting",
) -> MailMessage:
    return MailMessage(
        gmail_id=gmail_id,
        subject=subject,
        sender=sender,
        sender_name=sender_name,
        date=at,
        html=None,
        text=text,
    )


def confirmed(company: str | None = "Affirm", title: str | None = TITLE) -> ApplicationEmail:
    return ApplicationEmail(kind="confirmation", company=company, job_title=title)


def rejected(company: str = "Affirm", title: str | None = TITLE) -> ApplicationEmail:
    return ApplicationEmail(kind="rejection", company=company, job_title=title)


async def run(
    sessions: async_sessionmaker[AsyncSession],
    mailbox: FakeMailbox,
    llm: FakeLLM,
    settings: Settings,
) -> list[object]:
    return list(await import_from_email(sessions, mailbox, llm=llm, settings=settings, now=NOW))


async def outside_apps(db: AsyncSession) -> list[Application]:
    rows = await db.scalars(
        select(Application).where(Application.channel == ApplicationChannel.OUTSIDE)
    )
    return list(rows)


async def test_a_confirmation_is_recorded_as_an_application_sent_outside_teky(
    db: AsyncSession, sessions: async_sessionmaker[AsyncSession], settings: Settings
) -> None:
    mailbox = FakeMailbox(mail())
    llm = FakeLLM({"ApplicationEmail": [confirmed()]})

    [app_id] = await run(sessions, mailbox, llm, settings)

    app = await db.get_one(Application, app_id)
    assert (app.status, app.channel) == (ApplicationStatus.SUBMITTED, ApplicationChannel.OUTSIDE)
    assert app.submitted_at == app.applied_at == app.created_at == SENT
    assert app.resume_version_id is None
    job = await db.get_one(Job, app.job_id)
    assert job.title == TITLE
    assert job.apply_url == "https://mail.google.com/mail/u/0/#all/g1"
    assert job.description is None
    source = await db.scalar(select(JobSourceRecord).where(JobSourceRecord.job_id == job.id))
    assert source is not None
    assert (source.source, source.external_id) == (JobSource.MANUAL, "email-g1")
    [event] = await events_for(db, app.id)
    assert event.kind == "recorded_from_email"
    assert event.payload | {"job_id": None} == {
        "job_id": None,
        "subject": "Thank you for applying to Affirm",
        "sender": "no-reply@us.greenhouse-mail.io",
        "gmail_id": "g1",
        "received_at": SENT.isoformat(),
    }
    seen = await db.scalar(select(IngestedEmail).where(IngestedEmail.gmail_id == "g1"))
    assert seen is not None
    assert (seen.source, seen.parsed_count) == (JobSource.MANUAL, 1)

    [query] = mailbox.queries
    assert query.startswith("newer_than:180d -label:teky-alerts -from:me (")
    assert '"thanks for applying"' in query
    [call] = llm.calls
    assert call.model == settings.llm_model_fast
    assert call.messages[0]["content"].startswith('<untrusted source="email">\nFrom: Affirm')
    # The company can say so later, like for any other submitted application.
    await record_outcome(db, app, ApplicationOutcome.REJECTED)
    assert app.outcome is ApplicationOutcome.REJECTED


async def test_an_outside_application_rates_its_job_yes(
    db: AsyncSession, sessions: async_sessionmaker[AsyncSession], settings: Settings
) -> None:
    [app_id] = await run(
        sessions, FakeMailbox(mail()), FakeLLM({"ApplicationEmail": [confirmed()]}), settings
    )

    app = await db.get_one(Application, app_id)
    rating = await db.scalar(select(JobRating).where(JobRating.job_id == app.job_id))
    assert rating is not None
    assert (rating.verdict, rating.source) == (RatingVerdict.YES, RatingSource.APPLIED)
    assert rating.rated_at == SENT


async def test_a_job_teky_already_knows_is_matched_by_company_and_title(
    db: AsyncSession, sessions: async_sessionmaker[AsyncSession], settings: Settings
) -> None:
    closed = await make_job(
        db, "Software Engineer, Early-Career!", company="Affirm, Inc.", closed=True
    )
    open_one = await make_job(db, TITLE.upper(), company="Affirm")
    await make_job(db, "Product Manager", company="Affirm")
    jobs = await db.scalar(select(func.count()).select_from(Job))

    [app_id] = await run(
        sessions, FakeMailbox(mail()), FakeLLM({"ApplicationEmail": [confirmed()]}), settings
    )

    app = await db.get_one(Application, app_id)
    # Both titles are the same once normalized; an open posting wins.
    assert app.job_id == open_one.id
    assert closed.id != open_one.id
    assert await db.scalar(select(func.count()).select_from(Job)) == jobs


async def test_a_practice_run_doesnt_hide_a_real_application(
    db: AsyncSession, sessions: async_sessionmaker[AsyncSession], settings: Settings
) -> None:
    job = await make_job(db, TITLE, company="Affirm")
    await make_application(db, job, ApplicationStatus.PENDING_REVIEW, practice=True)

    recorded = await run(
        sessions, FakeMailbox(mail()), FakeLLM({"ApplicationEmail": [confirmed()]}), settings
    )

    assert len(recorded) == 1


async def test_teky_s_own_recent_submit_is_not_counted_twice(
    db: AsyncSession, sessions: async_sessionmaker[AsyncSession], settings: Settings
) -> None:
    job = await make_job(db, TITLE, company="Affirm")
    own = await make_application(db, job, ApplicationStatus.SUBMITTED)
    own.submitted_at = SENT - timedelta(minutes=3)
    await db.flush()

    recorded = await run(
        sessions, FakeMailbox(mail()), FakeLLM({"ApplicationEmail": [confirmed()]}), settings
    )

    assert recorded == []
    assert await outside_apps(db) == []
    seen = await db.scalar(select(IngestedEmail).where(IngestedEmail.gmail_id == "g1"))
    assert seen is not None
    assert seen.parsed_count == 0


async def test_teky_s_own_submit_under_another_title_is_not_counted_either(
    db: AsyncSession, sessions: async_sessionmaker[AsyncSession], settings: Settings
) -> None:
    job = await make_job(db, "Software Engineer I (Req 4471)", company="Affirm")
    own = await make_application(db, job, ApplicationStatus.NEEDS_HUMAN)
    own.applied_at = SENT - timedelta(minutes=2)
    await db.flush()

    recorded = await run(
        sessions, FakeMailbox(mail()), FakeLLM({"ApplicationEmail": [confirmed()]}), settings
    )

    assert recorded == []
    assert await outside_apps(db) == []


async def test_one_still_on_its_way_is_not_counted_either(
    db: AsyncSession, sessions: async_sessionmaker[AsyncSession], settings: Settings
) -> None:
    job = await make_job(db, TITLE, company="Affirm")
    await make_application(db, job, ApplicationStatus.NEEDS_HUMAN)

    recorded = await run(
        sessions, FakeMailbox(mail()), FakeLLM({"ApplicationEmail": [confirmed()]}), settings
    )

    assert recorded == []


async def test_applying_again_months_later_is_a_new_application(
    db: AsyncSession, sessions: async_sessionmaker[AsyncSession], settings: Settings
) -> None:
    job = await make_job(db, TITLE, company="Affirm")
    old = await make_application(db, job, ApplicationStatus.SUBMITTED)
    old.submitted_at = SENT - timedelta(days=120)
    await db.flush()

    [app_id] = await run(
        sessions, FakeMailbox(mail()), FakeLLM({"ApplicationEmail": [confirmed()]}), settings
    )

    assert (await db.get_one(Application, app_id)).job_id == job.id


@pytest.mark.parametrize(
    "message",
    [
        mail("Software engineering jobs for you", text="10 new jobs at Affirm and others"),
        mail("Your Affirm order", text="Your purchase is on its way."),
    ],
)
async def test_mail_that_reads_nothing_like_a_confirmation_never_reaches_the_model(
    db: AsyncSession,
    sessions: async_sessionmaker[AsyncSession],
    settings: Settings,
    message: MailMessage,
) -> None:
    llm = FakeLLM()
    assert await run(sessions, FakeMailbox(message), llm, settings) == []
    assert llm.calls == []
    assert await db.scalar(select(IngestedEmail.gmail_id)) == "g1"


@pytest.mark.parametrize(
    "answer",
    [
        ApplicationEmail(kind="other", company="Affirm", job_title=TITLE),
        confirmed(title=None),
        # Not a company the email names.
        confirmed(company="Initech"),
    ],
)
async def test_what_the_model_cannot_vouch_for_is_ignored(
    db: AsyncSession,
    sessions: async_sessionmaker[AsyncSession],
    settings: Settings,
    answer: ApplicationEmail,
) -> None:
    rejection = mail(
        "Thank you for your interest in Affirm",
        text="Thank you for applying. Unfortunately we won't be moving forward.",
    )
    llm = FakeLLM({"ApplicationEmail": [answer]})

    assert await run(sessions, FakeMailbox(rejection), llm, settings) == []
    assert await outside_apps(db) == []
    assert len(llm.calls) == 1


async def test_an_email_is_only_ever_read_once(
    db: AsyncSession, sessions: async_sessionmaker[AsyncSession], settings: Settings
) -> None:
    mailbox = FakeMailbox(mail())
    llm = FakeLLM({"ApplicationEmail": [confirmed()]})

    await run(sessions, mailbox, llm, settings)
    assert await run(sessions, mailbox, llm, settings) == []

    assert mailbox.fetched == ["g1"]
    assert len(llm.calls) == 1
    assert len(await outside_apps(db)) == 1


async def test_an_unreachable_model_leaves_the_email_for_the_next_run(
    db: AsyncSession, sessions: async_sessionmaker[AsyncSession], settings: Settings
) -> None:
    mailbox = FakeMailbox(mail())
    llm = FakeLLM({"ApplicationEmail": [LLMUnavailable("overloaded"), confirmed()]})

    assert await run(sessions, mailbox, llm, settings) == []
    assert await db.scalar(select(IngestedEmail.gmail_id)) is None
    assert len(await run(sessions, mailbox, llm, settings)) == 1


async def test_a_linkedin_easy_apply_counts_too(
    db: AsyncSession, sessions: async_sessionmaker[AsyncSession], settings: Settings
) -> None:
    easy = mail(
        "Jordan, your application was sent to Affirm",
        text=f"Your application was sent to Affirm\n{TITLE}\nAffirm · San Francisco, CA",
        sender="jobs-noreply@linkedin.com",
        gmail_id="li1",
    )
    llm = FakeLLM({"ApplicationEmail": [confirmed()]})

    [app_id] = await run(sessions, FakeMailbox(easy), llm, settings)

    app = await db.get_one(Application, app_id)
    assert app.channel is ApplicationChannel.OUTSIDE
    [event] = await events_for(db, app.id)
    assert event.payload["sender"] == "jobs-noreply@linkedin.com"


async def test_a_run_reads_at_most_fifty_emails(
    db: AsyncSession, sessions: async_sessionmaker[AsyncSession], settings: Settings
) -> None:
    mailbox = FakeMailbox(*(mail("Hello", text="", gmail_id=f"g{n}") for n in range(60)))

    await run(sessions, mailbox, FakeLLM(), settings)

    assert len(mailbox.fetched) == 50
    await run(sessions, mailbox, FakeLLM(), settings)
    assert len(mailbox.fetched) == 60


REJECTION = mail(
    "Your application to Affirm",
    text=(
        f"Thank you for your interest in the {TITLE} role. Unfortunately, we have decided to "
        "move forward with other candidates."
    ),
    gmail_id="r1",
    at=SENT + timedelta(days=10),
)


async def submitted(
    db: AsyncSession, title: str = TITLE, *, channel: ApplicationChannel = ApplicationChannel.ATS
) -> Application:
    app = await make_application(
        db, await make_job(db, title, company="Affirm"), ApplicationStatus.SUBMITTED
    )
    app.channel = channel
    app.submitted_at = app.applied_at = SENT
    await db.flush()
    return app


async def test_a_rejection_marks_the_application_it_is_about(
    db: AsyncSession, sessions: async_sessionmaker[AsyncSession], settings: Settings
) -> None:
    other = await submitted(db, "Data Engineer")
    app = await submitted(db)
    llm = FakeLLM({"ApplicationEmail": [rejected()]})

    assert await run(sessions, FakeMailbox(REJECTION), llm, settings) == [app.id]

    await db.refresh(app)
    await db.refresh(other)
    assert app.outcome is ApplicationOutcome.REJECTED
    assert other.outcome is ApplicationOutcome.NONE
    kinds = [e.kind for e in await events_for(db, app.id)]
    assert "outcome_recorded" in kinds
    assert "rejection_from_email" in kinds


async def test_a_rejection_naming_no_role_needs_a_lone_open_application(
    db: AsyncSession, sessions: async_sessionmaker[AsyncSession], settings: Settings
) -> None:
    app = await submitted(db, channel=ApplicationChannel.OUTSIDE)
    llm = FakeLLM({"ApplicationEmail": [rejected(title=None)]})
    assert await run(sessions, FakeMailbox(REJECTION), llm, settings) == [app.id]
    await db.refresh(app)
    assert app.outcome is ApplicationOutcome.REJECTED


async def test_a_vague_rejection_with_two_open_applications_is_left_alone(
    db: AsyncSession, sessions: async_sessionmaker[AsyncSession], settings: Settings
) -> None:
    first = await submitted(db, "Data Engineer")
    second = await submitted(db)
    llm = FakeLLM({"ApplicationEmail": [rejected(title=None)]})

    assert await run(sessions, FakeMailbox(REJECTION), llm, settings) == []
    for app in (first, second):
        await db.refresh(app)
        assert app.outcome is ApplicationOutcome.NONE


async def test_an_offer_is_never_overwritten_by_a_rejection(
    db: AsyncSession, sessions: async_sessionmaker[AsyncSession], settings: Settings
) -> None:
    app = await submitted(db)
    await record_outcome(db, app, ApplicationOutcome.OFFER)
    llm = FakeLLM({"ApplicationEmail": [rejected()]})

    assert await run(sessions, FakeMailbox(REJECTION), llm, settings) == []
    await db.refresh(app)
    assert app.outcome is ApplicationOutcome.OFFER


async def test_a_rejection_from_before_the_application_is_not_about_it(
    db: AsyncSession, sessions: async_sessionmaker[AsyncSession], settings: Settings
) -> None:
    app = await submitted(db)
    early = mail(
        REJECTION.subject, text=REJECTION.text or "", gmail_id="r0", at=SENT - timedelta(days=60)
    )
    llm = FakeLLM({"ApplicationEmail": [rejected()]})

    assert await run(sessions, FakeMailbox(early), llm, settings) == []
    await db.refresh(app)
    assert app.outcome is ApplicationOutcome.NONE


def interview(company: str = "Affirm", title: str | None = TITLE) -> ApplicationEmail:
    return ApplicationEmail(kind="interview", company=company, job_title=title)


INVITE = mail(
    "Phone Screen Request",
    text="We've reviewed your application and would like to invite you to a phone interview.",
    gmail_id="i1",
    at=SENT + timedelta(days=3),
)


async def test_an_interview_invitation_moves_the_application_on(
    db: AsyncSession, sessions: async_sessionmaker[AsyncSession], settings: Settings
) -> None:
    app = await submitted(db, channel=ApplicationChannel.OUTSIDE)
    llm = FakeLLM({"ApplicationEmail": [interview(title=None)]})

    assert await run(sessions, FakeMailbox(INVITE), llm, settings) == [app.id]

    await db.refresh(app)
    assert app.outcome is ApplicationOutcome.INTERVIEW
    [stage] = [e for e in await events_for(db, app.id) if e.kind == "interview"]
    assert stage.payload["kind"] == "other"
    assert stage.payload["gmail_id"] == "i1"
    assert stage.payload["subject"] == "Phone Screen Request"


async def test_each_stage_of_interviewing_is_kept_once(
    db: AsyncSession, sessions: async_sessionmaker[AsyncSession], settings: Settings
) -> None:
    app = await submitted(db)
    assessment = mail(
        "Action Required: Coding Assessment",
        text="Please complete this coding assessment on HackerRank within 7 days.",
        gmail_id="oa1",
        at=SENT + timedelta(days=1),
    )
    llm = FakeLLM(
        {
            "ApplicationEmail": [
                ApplicationEmail(kind="interview", company="Affirm", interview_kind="phone_screen"),
                ApplicationEmail(
                    kind="interview", company="Affirm", interview_kind="online_assessment"
                ),
            ]
        }
    )

    # The assessment, then the phone screen after it (read newest first); one already counted
    # isn't counted again.
    await run(sessions, FakeMailbox(assessment, INVITE), llm, settings)

    stages = [e.payload for e in await events_for(db, app.id) if e.kind == "interview"]
    assert sorted((s["kind"], s["gmail_id"]) for s in stages) == [
        ("online_assessment", "oa1"),
        ("phone_screen", "i1"),
    ]
    async with sessions() as session, session.begin():
        again = await session.get_one(Application, app.id)
        recorded = await record_interview(
            session,
            again,
            InterviewKind.PHONE_SCREEN,
            email=InterviewEmail(gmail_id="i1", subject="Phone Screen Request", sender="x"),
        )
    assert not recorded


async def test_an_interview_never_undoes_a_rejection(
    db: AsyncSession, sessions: async_sessionmaker[AsyncSession], settings: Settings
) -> None:
    app = await submitted(db)
    await record_outcome(db, app, ApplicationOutcome.REJECTED)
    llm = FakeLLM({"ApplicationEmail": [interview()]})

    assert await run(sessions, FakeMailbox(INVITE), llm, settings) == []
    await db.refresh(app)
    assert app.outcome is ApplicationOutcome.REJECTED


async def test_the_confirmation_is_read_before_the_interview_that_follows_it(
    db: AsyncSession, sessions: async_sessionmaker[AsyncSession], settings: Settings
) -> None:
    # Gmail lists the newest first; the application has to be on record before its answer.
    mailbox = FakeMailbox(INVITE, mail())
    llm = FakeLLM({"ApplicationEmail": [confirmed(), interview(title=None)]})

    await run(sessions, mailbox, llm, settings)

    [app] = await outside_apps(db)
    assert app.outcome is ApplicationOutcome.INTERVIEW
    assert mailbox.fetched == ["g1", "i1"]


async def test_a_shorter_company_name_still_finds_the_application(
    db: AsyncSession, sessions: async_sessionmaker[AsyncSession], settings: Settings
) -> None:
    job = await make_job(db, "AI Engineer I", company="Universal Leaf Tobacco Company, Inc.")
    app = await make_application(db, job, ApplicationStatus.SUBMITTED)
    app.submitted_at = SENT
    await db.flush()
    invite = mail(
        "Phone Interview",
        text="Universal Leaf would like to schedule a phone interview for AI Engineer I.",
        gmail_id="u1",
        at=SENT + timedelta(days=3),
    )
    llm = FakeLLM({"ApplicationEmail": [interview("Universal Leaf", "AI Engineer I")]})

    assert await run(sessions, FakeMailbox(invite), llm, settings) == [app.id]


LATER_TEXT = (
    "Hi Jordan, I reviewed your resume and your background could be a great fit for our "
    "Software Engineering Internship. Since you graduate in 2028, please apply for the June 2027 "
    "session instead. Email me around March and I'll make sure the team sees it.\n\n"
    "Priya Shah\nPeople Partner, Affirm"
)
NOTE = "Priya said to apply for the June 2027 session and email her around March."


def later_mail(**fields: object) -> MailMessage:
    defaults: dict[str, object] = {
        "text": LATER_TEXT,
        "sender": "priya.shah@affirm.example",
        "sender_name": "Priya Shah",
        "gmail_id": "l1",
        "at": SENT + timedelta(days=5),
    }
    return mail("Re: Your application", **(defaults | fields))  # type: ignore[arg-type]


def later(**fields: object) -> ApplicationEmail:
    defaults: dict[str, object] = {
        "kind": "later",
        "company": "Affirm",
        "job_title": None,
        "sender_title": "People Partner",
        "check_in_on": date(2027, 3, 1),
        "note": NOTE,
    }
    return ApplicationEmail.model_validate(defaults | fields)


async def contacts(db: AsyncSession) -> list[Contact]:
    return list(await db.scalars(select(Contact).order_by(Contact.created_at)))


async def test_a_not_now_but_later_email_saves_the_sender_to_check_in_with(
    db: AsyncSession, sessions: async_sessionmaker[AsyncSession], settings: Settings
) -> None:
    app = await submitted(db)
    llm = FakeLLM({"ApplicationEmail": [later()]})

    # Nothing changes on the application: "apply again later" is no outcome.
    assert await run(sessions, FakeMailbox(later_mail()), llm, settings) == []

    await db.refresh(app)
    assert app.outcome is ApplicationOutcome.NONE
    [contact] = await contacts(db)
    [event] = [e for e in await events_for(db, app.id) if e.kind == "later_from_email"]
    assert event.payload["contact_id"] == str(contact.id)
    assert (contact.full_name, contact.title, contact.kind) == (
        "Priya Shah",
        "People Partner",
        ContactKind.RECRUITER,
    )
    assert (contact.email, contact.email_status) == (
        "priya.shah@affirm.example",
        EmailStatus.VERIFIED,
    )
    assert (contact.source, contact.confidence) == ("email", 1.0)
    assert contact.replied_at == SENT + timedelta(days=5)
    assert (contact.check_in_on, contact.check_in_note) == (date(2027, 3, 1), NOTE)
    assert contact.notes == NOTE
    [event] = await events_for(db, contact.id)
    assert (event.kind, event.payload["check_in_on"]) == ("check_in_from_email", "2027-03-01")
    seen = await db.scalar(select(IngestedEmail).where(IngestedEmail.gmail_id == "l1"))
    assert seen is not None
    assert seen.parsed_count == 1
    [call] = llm.calls
    assert "Date: 2026-10-06" in call.messages[0]["content"]


async def test_a_check_in_date_before_the_email_is_dropped(
    db: AsyncSession, sessions: async_sessionmaker[AsyncSession], settings: Settings
) -> None:
    await submitted(db)
    llm = FakeLLM({"ApplicationEmail": [later(check_in_on=date(2026, 3, 1))]})

    await run(sessions, FakeMailbox(later_mail()), llm, settings)

    [contact] = await contacts(db)
    assert (contact.check_in_on, contact.check_in_note) == (None, NOTE)


async def test_a_person_inviting_the_user_to_interview_is_saved_too(
    db: AsyncSession, sessions: async_sessionmaker[AsyncSession], settings: Settings
) -> None:
    app = await submitted(db, channel=ApplicationChannel.OUTSIDE)
    invite = mail(
        INVITE.subject,
        text=INVITE.text or "",
        sender="sam@mail.affirm.example",
        sender_name="Sam Lee",
        gmail_id="i2",
        at=SENT + timedelta(days=3),
    )
    found = interview(title=None).model_copy(update={"sender_title": "Engineering Manager"})

    assert await run(
        sessions, FakeMailbox(invite), FakeLLM({"ApplicationEmail": [found]}), settings
    ) == [app.id]

    [contact] = await contacts(db)
    assert (contact.full_name, contact.kind, contact.check_in_on) == (
        "Sam Lee",
        ContactKind.OTHER,
        None,
    )
    assert (await events_for(db, contact.id))[0].kind == "saved_from_email"


@pytest.mark.parametrize(
    ("sender", "name"),
    [
        ("no-reply@affirm.example", "Priya Shah"),
        ("priya@example.com", "Priya Shah"),
        ("priya@us.greenhouse-mail.io", "Priya Shah"),
        ("priya@affirm.example", "Affirm Recruiting"),
        ("priya@affirm.example", "Talent Team"),
    ],
)
async def test_mail_from_no_person_at_the_company_saves_no_contact(
    db: AsyncSession,
    sessions: async_sessionmaker[AsyncSession],
    settings: Settings,
    sender: str,
    name: str,
) -> None:
    await submitted(db)
    message = later_mail(sender=sender, sender_name=name)

    await run(sessions, FakeMailbox(message), FakeLLM({"ApplicationEmail": [later()]}), settings)

    assert await contacts(db) == []


async def test_a_contact_the_user_edited_is_only_filled_in(
    db: AsyncSession, sessions: async_sessionmaker[AsyncSession], settings: Settings
) -> None:
    await submitted(db)
    company = await upsert_company(db, "Affirm")
    known = Contact(
        company_id=company.id,
        full_name="Priya Shah",
        title="Recruiting Lead",
        kind=ContactKind.HIRING_MANAGER,
        source="team_page",
        confidence=0.7,
        notes="met at the career fair",
        edited_at=SENT,
        replied_at=SENT + timedelta(days=30),
    )
    db.add(known)
    await db.flush()

    await run(
        sessions, FakeMailbox(later_mail()), FakeLLM({"ApplicationEmail": [later()]}), settings
    )

    [contact] = await contacts(db)
    await db.refresh(contact)
    assert contact.id == known.id
    assert (contact.title, contact.kind) == ("Recruiting Lead", ContactKind.HIRING_MANAGER)
    assert contact.email == "priya.shah@affirm.example"
    assert contact.source == "email,team_page"
    assert contact.notes == "met at the career fair"
    # The later reply already on record stays.
    assert contact.replied_at == SENT + timedelta(days=30)
    assert (contact.check_in_on, contact.check_in_note) == (date(2027, 3, 1), NOTE)


async def test_a_failed_confirmation_holds_back_the_rejection_that_follows_it(
    db: AsyncSession, sessions: async_sessionmaker[AsyncSession], settings: Settings
) -> None:
    mailbox = FakeMailbox(REJECTION, mail())
    llm = FakeLLM({"ApplicationEmail": [LLMUnavailable("overloaded"), confirmed(), rejected()]})

    assert await run(sessions, mailbox, llm, settings) == []
    # Read now, it would find no application and be marked read for good.
    assert mailbox.fetched == ["g1"]
    assert await db.scalar(select(func.count()).select_from(IngestedEmail)) == 0

    await run(sessions, mailbox, llm, settings)

    [app] = await outside_apps(db)
    assert app.outcome is ApplicationOutcome.REJECTED
    # When the company answered, not when Teky got round to reading it.
    assert app.outcome_at == REJECTION.date


class FlakyMailbox(FakeMailbox):
    def __init__(self, *messages: MailMessage, broken: str) -> None:
        super().__init__(*messages)
        self.broken = broken

    async def get_message(self, message_id: str) -> MailMessage:
        if message_id == self.broken:
            self.fetched.append(message_id)
            raise ValueError("malformed message")
        return await super().get_message(message_id)


async def test_an_email_that_never_reads_is_skipped_after_a_few_runs(
    db: AsyncSession, sessions: async_sessionmaker[AsyncSession], settings: Settings
) -> None:
    mailbox = FlakyMailbox(REJECTION, mail(), broken="g1")
    llm = FakeLLM({"ApplicationEmail": [rejected()]})

    for _ in range(MAX_READ_ATTEMPTS - 1):
        assert await run(sessions, mailbox, llm, settings) == []
    assert mailbox.fetched == ["g1"] * (MAX_READ_ATTEMPTS - 1)
    failed = await db.scalar(select(IngestedEmail).where(IngestedEmail.gmail_id == "g1"))
    assert failed is not None
    assert failed.error == "ValueError: malformed message"

    # The last try gives up on it and goes on to the next one.
    await run(sessions, mailbox, llm, settings)
    assert mailbox.fetched[-2:] == ["g1", "r1"]
    await run(sessions, mailbox, llm, settings)
    assert mailbox.fetched.count("g1") == MAX_READ_ATTEMPTS


async def test_an_email_that_reads_on_a_later_try_is_recorded(
    db: AsyncSession, sessions: async_sessionmaker[AsyncSession], settings: Settings
) -> None:
    mailbox = FlakyMailbox(mail(), broken="g1")
    llm = FakeLLM({"ApplicationEmail": [confirmed()]})
    await run(sessions, mailbox, llm, settings)

    mailbox.broken = ""
    assert len(await run(sessions, mailbox, llm, settings)) == 1

    seen = await db.scalar(select(IngestedEmail).where(IngestedEmail.gmail_id == "g1"))
    assert seen is not None
    assert (seen.parsed_count, seen.error) == (1, None)
    assert await run(sessions, mailbox, llm, settings) == []


async def test_a_store_failure_stops_the_run(
    db: AsyncSession,
    sessions: async_sessionmaker[AsyncSession],
    settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def down(*args: object, **kwargs: object) -> None:
        raise ConnectionError("database went away")

    monkeypatch.setattr(outside_applications, "_store", down)
    mailbox = FakeMailbox(REJECTION, mail())

    await run(sessions, mailbox, FakeLLM({"ApplicationEmail": [confirmed()]}), settings)

    assert mailbox.fetched == ["g1"]


async def test_a_title_only_matches_on_whole_words(
    db: AsyncSession, sessions: async_sessionmaker[AsyncSession], settings: Settings
) -> None:
    app = await submitted(db, "Engineering Manager")
    llm = FakeLLM({"ApplicationEmail": [rejected(title="Engineer")]})

    assert await run(sessions, FakeMailbox(REJECTION), llm, settings) == []
    await db.refresh(app)
    assert app.outcome is ApplicationOutcome.NONE


async def test_a_title_near_two_applications_is_left_alone(
    db: AsyncSession, sessions: async_sessionmaker[AsyncSession], settings: Settings
) -> None:
    first = await submitted(db, "Software Engineer - Payments (Remote)")
    second = await submitted(db, "Software Engineer - Lending (Remote)")
    llm = FakeLLM({"ApplicationEmail": [rejected(title="Software Engineer")]})

    assert await run(sessions, FakeMailbox(REJECTION), llm, settings) == []
    for app in (first, second):
        await db.refresh(app)
        assert app.outcome is ApplicationOutcome.NONE


async def test_a_title_near_one_application_still_finds_it(
    db: AsyncSession, sessions: async_sessionmaker[AsyncSession], settings: Settings
) -> None:
    app = await submitted(db, f"{TITLE} - Affirm (Remote)")
    await submitted(db, "Data Engineer")
    llm = FakeLLM({"ApplicationEmail": [rejected()]})

    assert await run(sessions, FakeMailbox(REJECTION), llm, settings) == [app.id]


async def test_the_answer_goes_to_the_application_still_waiting_on_one(
    db: AsyncSession, sessions: async_sessionmaker[AsyncSession], settings: Settings
) -> None:
    again = await submitted(db)
    # The newer one was already turned down, on another posting of the role.
    turned_down = await submitted(db)
    turned_down.submitted_at = SENT + timedelta(days=1)
    await record_outcome(db, turned_down, ApplicationOutcome.REJECTED)
    llm = FakeLLM({"ApplicationEmail": [interview()]})

    assert await run(sessions, FakeMailbox(INVITE), llm, settings) == [again.id]


async def test_a_later_email_naming_another_role_is_tied_to_no_application(
    db: AsyncSession, sessions: async_sessionmaker[AsyncSession], settings: Settings
) -> None:
    app = await submitted(db)
    llm = FakeLLM({"ApplicationEmail": [later(job_title="Product Design Intern")]})

    await run(sessions, FakeMailbox(later_mail()), llm, settings)

    assert "later_from_email" not in [e.kind for e in await events_for(db, app.id)]
    [contact] = await contacts(db)
    assert contact.check_in_on == date(2027, 3, 1)


async def test_a_form_the_user_sent_from_teky_s_window_is_not_counted_again(
    db: AsyncSession, sessions: async_sessionmaker[AsyncSession], settings: Settings
) -> None:
    job = await make_job(db, "Software Engineer I (Req 4471)", company="Affirm")
    own = await make_application(db, job, ApplicationStatus.NEEDS_HUMAN)
    # They closed the window before the confirmation page showed.
    own.handed_off_at = SENT - timedelta(minutes=10)
    await db.flush()

    recorded = await run(
        sessions, FakeMailbox(mail()), FakeLLM({"ApplicationEmail": [confirmed()]}), settings
    )

    assert recorded == []
    assert await outside_apps(db) == []


def test_a_label_with_a_space_is_quoted_in_the_search(settings: Settings) -> None:
    spaced = settings.model_copy(update={"gmail_alert_label": "job alerts"})
    assert outside_query(spaced, 30).startswith('newer_than:30d -label:"job alerts" -from:me (')


SEARCHED_PHRASES = (
    '("thank you for applying" OR "thanks for applying" OR "application received" OR '
    '"received your application" OR "your application was sent" OR "application submitted" OR '
    '"thank you for your application" OR "submitting your application" OR "interview" OR '
    '"phone screen" OR "next step" OR "assessment" OR "coding challenge" OR "hackerrank" OR '
    '"codesignal" OR "other candidates" OR "not moving forward" OR "not be moving forward" OR '
    '"move forward with" OR "your candidacy" OR "not been selected" OR '
    '"position has been filled" OR "reviewed your resume" OR "your background" OR "great fit" OR '
    '"good fit" OR "stay in touch" OR "keep in touch" OR "encourage you to apply" OR '
    '"apply again")'
)
ATS_SENDERS = (
    "greenhouse-mail.io OR greenhouse.io OR myworkday.com OR myworkdayjobs.com OR iam.ibm.com OR "
    "ashbyhq.com OR lever.co OR smartrecruiters.com OR icims.com OR successfactors.com OR "
    "successfactors.eu OR taleo.net OR oraclecloud.com OR eightfold.ai OR jobvite.com OR "
    "workablemail.com"
)


def whole_inbox(settings: Settings) -> Settings:
    return settings.model_copy(
        update={"gmail_alert_label": "teky-alerts", "gmail_ats_senders_only": False}
    )


def senders_only(settings: Settings) -> Settings:
    return whole_inbox(settings).model_copy(update={"gmail_ats_senders_only": True})


def test_the_whole_inbox_search_is_unchanged(settings: Settings) -> None:
    expected = f"newer_than:30d -label:teky-alerts -from:me {SEARCHED_PHRASES}"
    assert outside_query(whole_inbox(settings), 30) == expected
    assert outside_query(whole_inbox(settings), 30, ["acme.example"]) == expected


def test_senders_only_searches_mail_from_the_application_senders(settings: Settings) -> None:
    assert outside_query(senders_only(settings), 30) == (
        f"newer_than:30d -label:teky-alerts -from:me from:({ATS_SENDERS}) {SEARCHED_PHRASES}"
    )


async def applied(db: AsyncSession, company: str, *, days_ago: int) -> None:
    app = await make_application(
        db, await make_job(db, company=company), ApplicationStatus.SUBMITTED
    )
    app.submitted_at = NOW - timedelta(days=days_ago)
    await db.flush()


async def test_senders_only_adds_the_companies_applied_to_lately(
    db: AsyncSession, sessions: async_sessionmaker[AsyncSession], settings: Settings
) -> None:
    await upsert_company(db, "Acme", domain="acme.example")
    await upsert_company(db, "Hooli", domain="hooli.example")
    await upsert_company(db, "Initech", domain="initech.example")
    await applied(db, "Hooli", days_ago=40)
    await applied(db, "Acme", days_ago=60)
    await applied(db, "Acme", days_ago=10)
    await applied(db, "Globex", days_ago=10)
    await applied(db, "Initech", days_ago=181)
    mailbox = FakeMailbox()

    await run(sessions, mailbox, FakeLLM({}), senders_only(settings))

    # Newest application first, each company once; none for Globex, which has no domain.
    assert mailbox.queries == [
        "newer_than:180d -label:teky-alerts -from:me "
        f"from:({ATS_SENDERS} OR acme.example OR hooli.example) {SEARCHED_PHRASES}"
    ]


async def test_senders_only_counts_a_company_only_once_an_application_went_in(
    db: AsyncSession, sessions: async_sessionmaker[AsyncSession], settings: Settings
) -> None:
    await upsert_company(db, "Acme", domain="acme.example")
    await upsert_company(db, "Hooli", domain="hooli.example")
    await upsert_company(db, "Initech", domain="initech.example")
    # Teky matched this one by itself; nothing was ever sent.
    await make_application(db, await make_job(db, company="Acme"), ApplicationStatus.MATCHED)
    await applied(db, "Hooli", days_ago=5)
    # Made long before the search reaches back, sent within it.
    late = await make_application(
        db, await make_job(db, company="Initech"), ApplicationStatus.SUBMITTED
    )
    late.created_at = NOW - timedelta(days=300)
    late.submitted_at = NOW - timedelta(days=3)
    await db.flush()
    mailbox = FakeMailbox()

    await run(sessions, mailbox, FakeLLM({}), senders_only(settings))

    assert mailbox.queries == [
        "newer_than:180d -label:teky-alerts -from:me "
        f"from:({ATS_SENDERS} OR initech.example OR hooli.example) {SEARCHED_PHRASES}"
    ]


async def test_the_whole_inbox_search_leaves_the_companies_out(
    db: AsyncSession, sessions: async_sessionmaker[AsyncSession], settings: Settings
) -> None:
    await upsert_company(db, "Acme", domain="acme.example")
    await applied(db, "Acme", days_ago=10)
    mailbox = FakeMailbox()

    await run(sessions, mailbox, FakeLLM({}), whole_inbox(settings))

    assert mailbox.queries == [f"newer_than:180d -label:teky-alerts -from:me {SEARCHED_PHRASES}"]


@pytest.mark.parametrize(
    "domain",
    [
        "acme.example OR me",
        'acme".example',
        "acme.example)",
        "(acme.example",
        "-acme.example",
        "acme_co.example",
        "acme.example\n",
        "\u212aacme.example",
        "",
    ],
)
def test_a_domain_that_is_no_plain_hostname_stays_out_of_the_search(
    settings: Settings, domain: str
) -> None:
    query = outside_query(senders_only(settings), 30, [domain, "globex.example"])

    assert query == (
        "newer_than:30d -label:teky-alerts -from:me "
        f"from:({ATS_SENDERS} OR globex.example) {SEARCHED_PHRASES}"
    )


def test_senders_only_stops_at_fifty_company_domains(settings: Settings) -> None:
    domains = [f"company-{n}.example" for n in range(51)]

    query = outside_query(senders_only(settings), 30, domains)

    assert query.count(".example") == 50
    assert "company-49.example" in query
    assert "company-50.example" not in query


def test_a_domain_left_out_of_the_search_takes_no_place_among_the_fifty(
    settings: Settings,
) -> None:
    domains = ["acme.example OR me", *(f"company-{n}.example" for n in range(50))]

    query = outside_query(senders_only(settings), 30, domains)

    assert query.count(".example") == 50
    assert "company-49.example" in query


# Gmail's from: also finds these: a display name, a longer domain and one that only starts alike.
@pytest.mark.parametrize(
    "message",
    [
        mail(sender="payroll@other.example", sender_name="ADP.com Payroll"),
        mail(sender="no-reply@other.example", sender_name="jobs@greenhouse.io"),
        mail(sender="someone@lever.co.uk"),
        mail(sender="x@greenhouse.io.other.example"),
        mail(sender="x@notgreenhouse.io"),
        mail(sender="greenhouse.io"),
    ],
)
async def test_senders_only_never_shows_the_model_mail_from_any_other_sender(
    db: AsyncSession,
    sessions: async_sessionmaker[AsyncSession],
    settings: Settings,
    message: MailMessage,
) -> None:
    mailbox = FakeMailbox(message)
    llm = FakeLLM({"ApplicationEmail": [confirmed()]})

    assert await run(sessions, mailbox, llm, senders_only(settings)) == []
    assert await run(sessions, mailbox, llm, senders_only(settings)) == []

    assert llm.calls == []
    assert await outside_apps(db) == []
    # On record as read, so it isn't fetched again every hour.
    assert mailbox.fetched == ["g1"]
    seen = await db.scalar(select(IngestedEmail).where(IngestedEmail.gmail_id == "g1"))
    assert seen is not None
    assert seen.parsed_count == 0


@pytest.mark.parametrize(
    "sender",
    ["no-reply@us.greenhouse-mail.io", "careers@acme.example", "talent@mail.acme.example"],
)
async def test_senders_only_reads_mail_from_a_searched_sender(
    db: AsyncSession, sessions: async_sessionmaker[AsyncSession], settings: Settings, sender: str
) -> None:
    await upsert_company(db, "Acme", domain="Acme.Example")
    await applied(db, "Acme", days_ago=10)
    llm = FakeLLM({"ApplicationEmail": [confirmed()]})

    recorded = await run(sessions, FakeMailbox(mail(sender=sender)), llm, senders_only(settings))

    assert len(llm.calls) == 1
    assert len(recorded) == 1


async def test_the_whole_inbox_search_reads_mail_from_any_sender(
    db: AsyncSession, sessions: async_sessionmaker[AsyncSession], settings: Settings
) -> None:
    message = mail(sender="payroll@other.example", sender_name="ADP.com Payroll")
    llm = FakeLLM({"ApplicationEmail": [confirmed()]})

    recorded = await run(sessions, FakeMailbox(message), llm, whole_inbox(settings))

    assert len(llm.calls) == 1
    assert len(recorded) == 1
