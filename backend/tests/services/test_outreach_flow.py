"""The whole outreach path on fakes: an application goes in, people are found at its company,
the best two get drafts, a person approves them, they go out from Gmail, one gets an answer, and
only the other is followed up."""

import random
from collections.abc import AsyncIterator
from datetime import datetime, timedelta

import httpx
import pytest
import respx
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from teky.config import Settings
from teky.db.models import Application, Contact, OutreachDraft
from teky.domain.applications import ApplicationStatus
from teky.domain.enums import ReviewStatus
from teky.domain.outreach import OutreachKind, OutreachStatus
from teky.http import create_http_client
from teky.llm.fake import FakeLLM
from teky.resume.models import MasterResume, load_master
from teky.services.jobs import upsert_company
from teky.services.outreach import (
    draft_due_follow_ups,
    schedule_email,
    send_due_emails,
    track_replies,
)
from teky.services.suggestions import mark_suggested, suggest_outreach
from teky.services.workflow import resolve_review, transition_application
from tests.factories import make_application, make_job, reviews_for
from tests.gmail_fakes import FakeGmail
from tests.network.conftest import FakeMx, no_sleep
from tests.network.test_discovery import about_page_people, mock_site
from tests.resume.canned import FIXTURES, MASTER
from tests.services.test_outreach import FOLLOW_UP, NOW, connect_gmail, prefs, writing

pytestmark = pytest.mark.db

BODY = (
    "Hi {first},\n\nI applied for the Software Engineer Intern role at Acme Robotics. At Cobalt "
    "Labs I built a rate-limiting service in Go backed by Redis that cut noisy-neighbor "
    "incidents by 70%.\n\nWould you be open to a short call?\n\nThanks,\nJordan"
)


@pytest.fixture
async def http(settings: Settings) -> AsyncIterator[httpx.AsyncClient]:
    fast = settings.model_copy(update={"http_requests_per_second": 1000.0, "http_burst": 100})
    async with create_http_client(fast, sleep=no_sleep) as client:
        yield client


@pytest.fixture
def config(settings: Settings) -> Settings:
    return settings.model_copy(
        update={"profile_path": FIXTURES / "profile.yaml", "llm_model_fast": "fast"}
    )


@pytest.fixture(scope="module")
def master() -> MasterResume:
    return load_master(MASTER)


async def submitted(db: AsyncSession) -> Application:
    await upsert_company(db, "Acme Robotics", domain="acme.example")
    job = await make_job(db, "Software Engineer Intern - Perception", company="Acme Robotics")
    app = await make_application(db, job, ApplicationStatus.APPROVED)
    await transition_application(db, app, ApplicationStatus.SUBMITTING)
    return await transition_application(db, app, ApplicationStatus.SUBMITTED)


async def approve(db: AsyncSession, draft: OutreachDraft, at: datetime) -> None:
    [item] = await reviews_for(db, draft.id, ReviewStatus.PENDING)
    await resolve_review(db, item, ReviewStatus.APPROVED)
    await schedule_email(db, draft, prefs=prefs(), now=at, rng=random.Random(7))


async def send_each(
    sessions: async_sessionmaker[AsyncSession], gmail: FakeGmail, drafts: list[OutreachDraft]
) -> tuple[list[str], datetime]:
    # Each goes out on the worker tick just after its own slot, a few minutes apart.
    outcomes: list[str] = []
    sent_at = NOW
    for draft in sorted(drafts, key=lambda d: d.scheduled_for or NOW):
        assert draft.scheduled_for is not None
        sent_at = draft.scheduled_for + timedelta(minutes=1)
        report = await send_due_emails(sessions, gmail, prefs=prefs(), now=sent_at)
        outcomes += report.outcomes.values()
    return outcomes, sent_at


async def test_from_submitted_application_to_one_follow_up(
    db: AsyncSession,
    http: httpx.AsyncClient,
    respx_mock: respx.MockRouter,
    config: Settings,
    master: MasterResume,
) -> None:
    sessions = async_sessionmaker(
        bind=db.bind, expire_on_commit=False, join_transaction_mode="create_savepoint"
    )
    await connect_gmail(db)
    app = await submitted(db)

    # The sweep would queue this one; the job it queues is suggest_outreach.
    assert await mark_suggested(db, app.id)

    mock_site(respx_mock)
    respx_mock.route(host="api.github.com").respond(404)
    llm = FakeLLM({"Writing": [writing(BODY.format(first=n)) for n in ("Marcus", "José")]})
    about_page_people(llm)

    drafted = await suggest_outreach(
        sessions,
        app.id,
        http=http,
        llm=llm,
        master=master,
        settings=config,
        prefs=prefs(),
        mx_check=FakeMx({"acme.example": True}),
    )

    assert not any("linkedin" in c.request.url.host for c in respx_mock.calls)
    drafts = [await db.get_one(OutreachDraft, i) for i in drafted]
    people = [await db.get_one(Contact, d.contact_id) for d in drafts]
    assert [(p.full_name, d.kind) for p, d in zip(people, drafts, strict=True)] == [
        ("Marcus O'Neil", OutreachKind.RECRUITER_EMAIL),
        ("José Álvarez", OutreachKind.HIRING_MANAGER_EMAIL),
    ]
    assert all(d.status is OutreachStatus.PENDING_REVIEW for d in drafts)
    recruiter, manager = drafts

    # Nothing goes out while the drafts sit in review.
    assert (await send_due_emails(sessions, FakeGmail(), prefs=prefs(), now=NOW)).outcomes == {}

    for draft in drafts:
        await approve(db, draft, NOW)
        assert draft.status is OutreachStatus.SCHEDULED

    gmail = FakeGmail()
    outcomes, sent_at = await send_each(sessions, gmail, drafts)
    assert outcomes == ["sent", "sent"]
    assert [str(m["To"]) for m, _ in gmail.sent] == [
        "Marcus O'Neil <marcus.oneil@acme.example>",
        "José Álvarez <jose.alvarez@acme.example>",
    ]
    for draft in drafts:
        await db.refresh(draft)
    assert recruiter.gmail_thread_id is not None
    assert manager.gmail_thread_id is not None

    gmail.reply(recruiter.gmail_thread_id)
    tracked = await track_replies(sessions, gmail, now=sent_at + timedelta(hours=1))
    assert tracked.replied == [recruiter.gmail_thread_id]
    await db.refresh(recruiter)
    assert recruiter.status is OutreachStatus.REPLIED
    marcus = await db.get_one(Contact, recruiter.contact_id)
    await db.refresh(marcus)
    assert marcus.replied_at is not None

    # A week on, only the unanswered thread gets its one follow-up.
    due = sent_at + timedelta(days=8)
    await track_replies(sessions, gmail, now=due)
    followups = FakeLLM({"Writing": [writing(FOLLOW_UP, None)] * 2})
    [follow_up_id] = await draft_due_follow_ups(
        sessions, llm=followups, master=master, settings=config, prefs=prefs(), now=due
    )
    follow_up = await db.get_one(OutreachDraft, follow_up_id)
    assert (follow_up.follow_up_of_id, follow_up.status) == (
        manager.id,
        OutreachStatus.PENDING_REVIEW,
    )
    assert (
        await draft_due_follow_ups(
            sessions, llm=followups, master=master, settings=config, prefs=prefs(), now=due
        )
        == []
    )

    # The answer lands before the approved follow-up's slot, so it never goes out.
    await approve(db, follow_up, due)
    gmail.reply(manager.gmail_thread_id)
    assert follow_up.scheduled_for is not None
    await send_due_emails(
        sessions, gmail, prefs=prefs(), now=follow_up.scheduled_for + timedelta(minutes=1)
    )

    assert len(gmail.sent) == 2
    await db.refresh(follow_up)
    assert follow_up.status is OutreachStatus.CANCELLED
    statuses = await db.scalars(
        select(OutreachDraft.status).where(OutreachDraft.application_id == app.id)
    )
    assert sorted(statuses) == ["cancelled", "replied", "replied"]
