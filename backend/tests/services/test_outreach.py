import asyncio
import base64
import random
import string
import uuid
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from email import message_from_bytes

import pytest
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from teky.config import Settings
from teky.db.models import Application, Contact, Notification, OAuthCredential, OutreachDraft
from teky.domain.applications import ApplicationStatus
from teky.domain.enums import (
    ContactKind,
    EmailStatus,
    EntityType,
    NotificationKind,
    OutreachChannel,
    ReviewStatus,
)
from teky.domain.outreach import OutreachKind, OutreachStatus
from teky.ingest.gmail import SCOPES, GmailClient, ThreadMessage
from teky.llm.fake import FakeLLM
from teky.network.drafting import Writing
from teky.preferences import DailyCaps, Outreach, Preferences
from teky.resume.models import MasterResume, load_master
from teky.services import outreach
from teky.services.events import record_event
from teky.services.outreach import (
    CannotDraft,
    DraftLocked,
    SendOutcome,
    build_email,
    classify_message,
    draft_due_check_ins,
    draft_due_follow_ups,
    draft_outside_transaction,
    due_check_ins,
    due_follow_ups,
    edit_draft,
    recover_stuck_sends,
    schedule_email,
    send_due_emails,
    track_replies,
)
from teky.services.workflow import resolve_review, transition_outreach
from tests.factories import events_for, make_application, make_job, reviews_for
from tests.gmail_fakes import FakeGmail, incoming
from tests.ingest.test_gmail import ThreadService, credentials
from tests.resume.canned import FIXTURES, MASTER

pytestmark = pytest.mark.db

ZONE = "America/New_York"
# Tuesday 10am in New York.
NOW = datetime(2026, 10, 20, 14, tzinfo=UTC)
LATER = NOW + timedelta(hours=2)

BODY = (
    "Hi Ada,\n\nI applied for the Backend Engineer role at {company}. At Cobalt Labs I built a "
    "rate-limiting service in Go backed by Redis that cut noisy-neighbor incidents by 70%.\n\n"
    "Would you be open to a short call?\n\nThanks,\nJordan"
)
FOLLOW_UP = "Hi Ada,\n\nFollowing up on my note about the role. Is a short call possible?\n\nJordan"

NOTE_CHARS = Outreach().connection_note_chars


def prefs(cap: int = 5, follow_up_days: int = 5) -> Preferences:
    return Preferences(
        titles=["Engineer"],
        timezone=ZONE,
        daily_caps=DailyCaps(outreach_per_day=cap),
        outreach=Outreach(follow_up_after_business_days=follow_up_days),
    )


@pytest.fixture(scope="module")
def master() -> MasterResume:
    return load_master(MASTER)


@pytest.fixture
def config(settings: Settings) -> Settings:
    return settings.model_copy(update={"profile_path": FIXTURES / "profile.yaml"})


@pytest.fixture
def sessions(db: AsyncSession) -> async_sessionmaker[AsyncSession]:
    return async_sessionmaker(
        bind=db.bind, expire_on_commit=False, join_transaction_mode="create_savepoint"
    )


def writing(body: str, subject: str | None = "Backend Engineer application") -> dict[str, object]:
    return Writing(subject=subject, body=body, fact_ids=["exp.cobalt.1"]).model_dump()


async def connect_gmail(db: AsyncSession, scopes: tuple[str, ...] = SCOPES) -> None:
    db.add(OAuthCredential(provider="gmail", encrypted_token=b"sealed", scopes=list(scopes)))
    await db.flush()


@dataclass
class Setup:
    app: Application
    contact: Contact
    company: str


async def setup(db: AsyncSession, **contact: object) -> Setup:
    # Letters only, so the name can't read as a number in the draft.
    company = f"Acme {''.join(random.choices(string.ascii_lowercase, k=8)).title()}"
    job = await make_job(db, company=company)
    app = await make_application(db, job, ApplicationStatus.TAILORED)
    fields: dict[str, object] = {
        "full_name": "Ada Lovelace",
        "title": "Technical Recruiter",
        "kind": ContactKind.RECRUITER,
        "email": "ada@acme.dev",
        "email_status": EmailStatus.LIKELY,
        "source": "manual",
        "confidence": 0.9,
    }
    person = Contact(company_id=job.company_id, **(fields | contact))
    db.add(person)
    await db.flush()
    return Setup(app, person, company)


@dataclass
class Harness:
    db: AsyncSession
    sessions: async_sessionmaker[AsyncSession]
    settings: Settings
    master: MasterResume
    gmail: FakeGmail

    async def draft(
        self,
        s: Setup,
        kind: OutreachKind = OutreachKind.RECRUITER_EMAIL,
        *replies: dict[str, object],
    ) -> OutreachDraft:
        llm = FakeLLM({"Writing": list(replies) or [writing(BODY.format(company=s.company))]})
        draft_id = await draft_outside_transaction(
            self.sessions,
            s.app.id,
            s.contact.id,
            kind,
            llm=llm,
            master=self.master,
            settings=self.settings,
            note_chars=NOTE_CHARS,
        )
        return await self.db.get_one(OutreachDraft, draft_id)

    async def approve(self, draft: OutreachDraft, *, cap: int = 5) -> OutreachDraft:
        [item] = await reviews_for(self.db, draft.id, ReviewStatus.PENDING)
        await resolve_review(self.db, item, ReviewStatus.APPROVED)
        return await schedule_email(self.db, draft, prefs=prefs(cap), now=NOW, rng=random.Random(3))

    async def scheduled(self, s: Setup | None = None, *, cap: int = 5) -> OutreachDraft:
        return await self.approve(await self.draft(s or await setup(self.db)), cap=cap)

    async def send(self, *, at: datetime | None = None, cap: int = 5) -> outreach.SendReport:
        report = await send_due_emails(
            self.sessions,
            self.gmail,
            prefs=prefs(cap),
            now=at or await self.first_due(),
            rng=random.Random(5),
        )
        return report

    async def first_due(self) -> datetime:
        # Just after the earliest slot, the way the worker's five-minute tick finds it.
        first = await self.db.scalar(
            select(func.min(OutreachDraft.scheduled_for)).where(
                OutreachDraft.status == OutreachStatus.SCHEDULED
            )
        )
        return (first or LATER) + timedelta(minutes=1)

    async def track(self, at: datetime, threads: list[str] | None = None) -> outreach.TrackReport:
        report = await track_replies(self.sessions, self.gmail, now=at, thread_ids=threads)
        return report

    async def notes(self, kind: NotificationKind) -> list[Notification]:
        rows = await self.db.scalars(select(Notification).where(Notification.kind == kind))
        return list(rows)


@pytest.fixture
async def h(
    db: AsyncSession,
    sessions: async_sessionmaker[AsyncSession],
    config: Settings,
    master: MasterResume,
) -> Harness:
    await connect_gmail(db)
    return Harness(db, sessions, config, master, FakeGmail())


async def kinds(db: AsyncSession, entity_id: uuid.UUID) -> list[str]:
    return [e.kind for e in await events_for(db, entity_id)]


class TestDrafting:
    async def test_a_draft_goes_to_review_with_its_facts(self, h: Harness) -> None:
        s = await setup(h.db)
        draft = await h.draft(s)

        assert draft.status is OutreachStatus.PENDING_REVIEW
        assert (draft.channel, draft.kind) == (OutreachChannel.EMAIL, OutreachKind.RECRUITER_EMAIL)
        assert (draft.fact_ids, draft.violations) == (["exp.cobalt.1"], [])
        assert draft.subject == "Backend Engineer application"
        [item] = await reviews_for(h.db, draft.id, ReviewStatus.PENDING)
        assert item.reason is None
        assert "drafted" in await kinds(h.db, draft.id)

    async def test_a_draft_that_keeps_inventing_is_flagged_for_review(self, h: Harness) -> None:
        invented = writing("Hi Ada,\n\nAt Google I built Scala services.\n\nCould we talk?\n\nJ")
        draft = await h.draft(await setup(h.db), OutreachKind.RECRUITER_EMAIL, invented, invented)

        assert draft.status is OutreachStatus.PENDING_REVIEW
        assert "names not in the resume: Google" in draft.violations
        [item] = await reviews_for(h.db, draft.id, ReviewStatus.PENDING)
        assert item.reason is not None
        assert item.reason.startswith("check before sending: ")
        [drafted] = [e for e in await events_for(h.db, draft.id) if e.kind == "drafted"]
        assert drafted.payload["attempts"] == 2

    async def test_a_linkedin_note_needs_no_email(self, h: Harness) -> None:
        s = await setup(h.db, email=None, linkedin_url="https://www.linkedin.com/in/ada")
        note = writing("Hi Ada, I applied for Backend Engineer and would like to connect.", None)
        draft = await h.draft(s, OutreachKind.LINKEDIN_CONNECTION_NOTE, note)
        assert (draft.channel, draft.subject) == (OutreachChannel.LINKEDIN, None)

    async def test_an_email_needs_a_usable_address(self, h: Harness) -> None:
        with pytest.raises(CannotDraft, match="no email address"):
            await h.draft(await setup(h.db, email=None))
        with pytest.raises(CannotDraft, match="marked invalid"):
            await h.draft(await setup(h.db, email_status=EmailStatus.INVALID))

    async def test_the_contact_has_to_work_at_the_jobs_company(self, h: Harness) -> None:
        s, other = await setup(h.db), await setup(h.db)
        with pytest.raises(CannotDraft, match="doesn't work at"):
            await h.draft(Setup(s.app, other.contact, s.company))

    async def test_follow_ups_are_not_drafted_by_hand(self, h: Harness) -> None:
        with pytest.raises(CannotDraft):
            await h.draft(await setup(h.db), OutreachKind.FOLLOW_UP_EMAIL)


class TestEditing:
    async def test_an_edit_is_checked_again_and_recorded(self, h: Harness) -> None:
        draft = await h.draft(await setup(h.db))

        await edit_draft(
            h.db,
            draft,
            subject=None,
            body=draft.body.replace("Cobalt Labs", "Google"),
            master=h.master,
            settings=h.settings,
            note_chars=NOTE_CHARS,
        )

        assert draft.violations == ["names not in the resume: Google"]
        [item] = await reviews_for(h.db, draft.id, ReviewStatus.PENDING)
        assert item.reason == "check before sending: names not in the resume: Google"
        [edited] = [e for e in await events_for(h.db, draft.id) if e.kind == "edited"]
        assert edited.payload["fields"] == ["body"]
        assert edited.payload["violations"] == draft.violations

    async def test_an_approved_draft_cant_be_edited(self, h: Harness) -> None:
        draft = await h.scheduled()
        with pytest.raises(DraftLocked):
            await edit_draft(
                h.db,
                draft,
                subject="New",
                body=None,
                master=h.master,
                settings=h.settings,
                note_chars=NOTE_CHARS,
            )


class TestScheduling:
    async def test_approval_books_a_slot_in_working_hours(self, h: Harness) -> None:
        draft = await h.scheduled()

        assert draft.status is OutreachStatus.SCHEDULED
        assert draft.scheduled_for is not None
        assert NOW < draft.scheduled_for < NOW + timedelta(minutes=45)
        assert "scheduled" in await kinds(h.db, draft.id)

    async def test_the_daily_cap_pushes_the_next_approval_to_tomorrow(self, h: Harness) -> None:
        first = await h.scheduled(cap=1)
        second = await h.scheduled(cap=1)
        assert first.scheduled_for is not None
        assert second.scheduled_for is not None
        assert second.scheduled_for.date() == first.scheduled_for.date() + timedelta(days=1)

    async def test_an_approved_linkedin_draft_waits_for_the_extension(self, h: Harness) -> None:
        s = await setup(h.db, linkedin_url="https://www.linkedin.com/in/ada")
        note = writing("Hi Ada, I applied for Backend Engineer and would like to connect.", None)
        draft = await h.approve(await h.draft(s, OutreachKind.LINKEDIN_CONNECTION_NOTE, note))
        assert (draft.status, draft.scheduled_for) == (OutreachStatus.APPROVED, None)


class TestSending:
    async def test_a_due_email_goes_out_as_plain_text_from_gmail(self, h: Harness) -> None:
        draft = await h.scheduled()

        report = await h.send()

        assert report.outcomes == {draft.id: SendOutcome.SENT}
        [(message, thread)] = h.gmail.sent
        assert thread is None
        assert message["To"] == "Ada Lovelace <ada@acme.dev>"
        assert message["Subject"] == "Backend Engineer application"
        assert message.get_content_type() == "text/plain"
        assert not message.is_multipart()
        assert "<img" not in message.get_content()
        await h.db.refresh(draft)
        assert draft.status is OutreachStatus.SENT
        assert draft.gmail_message_id is not None
        assert draft.gmail_thread_id is not None
        assert draft.send_claimed_at is not None
        assert "sent" in await kinds(h.db, draft.id)

    async def test_nothing_goes_out_before_its_time(self, h: Harness) -> None:
        await h.scheduled()
        assert (await h.send(at=NOW)).outcomes == {}
        assert h.gmail.sent == []

    async def test_a_sent_email_is_never_sent_again(self, h: Harness) -> None:
        await h.scheduled()
        await h.send()
        assert (await h.send(at=LATER + timedelta(hours=1))).outcomes == {}
        assert len(h.gmail.sent) == 1

    async def test_a_send_that_breaks_is_handed_over_not_retried(self, h: Harness) -> None:
        draft = await h.scheduled()
        h.gmail.fail_with = TimeoutError("socket timed out")

        assert (await h.send()).outcomes == {draft.id: SendOutcome.FAILED}
        await h.db.refresh(draft)
        assert draft.status is OutreachStatus.FAILED
        assert draft.failure_reason is not None
        assert "Sent folder" in draft.failure_reason
        [note] = await h.notes(NotificationKind.OUTREACH_ATTENTION)
        assert note.payload["draft_id"] == str(draft.id)

        h.gmail.fail_with = None
        assert (await h.send(at=LATER + timedelta(days=1))).outcomes == {}
        assert h.gmail.sent == []

    async def test_a_scheduled_email_nobody_approved_is_cancelled_not_sent(
        self, h: Harness
    ) -> None:
        draft = await h.scheduled()
        [item] = await reviews_for(h.db, draft.id, ReviewStatus.APPROVED)
        item.status = ReviewStatus.PENDING
        await h.db.flush()

        assert (await h.send()).outcomes == {draft.id: SendOutcome.CANCELLED}
        assert h.gmail.sent == []
        await h.db.refresh(draft)
        assert draft.status is OutreachStatus.CANCELLED
        assert draft.send_claimed_at is None

        assert (await h.send(at=LATER + timedelta(days=1))).outcomes == {}
        assert h.gmail.sent == []

    async def test_a_send_cut_off_partway_ends_failed_and_is_not_retried(
        self, h: Harness, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        draft = await h.scheduled()

        async def cut_off(*args: object, **kwargs: object) -> None:
            raise asyncio.CancelledError

        with monkeypatch.context() as patched:
            patched.setattr(h.gmail, "send", cut_off)
            with pytest.raises(asyncio.CancelledError):
                await h.send()

        await h.db.refresh(draft)
        assert draft.status is OutreachStatus.FAILED
        assert draft.failure_reason is not None
        assert "it was cancelled" in draft.failure_reason
        [note] = await h.notes(NotificationKind.OUTREACH_ATTENTION)
        assert note.payload["draft_id"] == str(draft.id)

        assert (await h.send(at=LATER + timedelta(days=1))).outcomes == {}
        assert h.gmail.sent == []

    async def test_a_send_a_dead_worker_left_in_flight_goes_to_a_person(self, h: Harness) -> None:
        draft = await h.scheduled()
        draft.send_claimed_at = NOW
        await transition_outreach(h.db, draft, OutreachStatus.SENDING)

        assert await recover_stuck_sends(h.db, now=NOW + timedelta(minutes=5)) == []
        assert await recover_stuck_sends(h.db, now=NOW + timedelta(minutes=20)) == [draft.id]
        assert draft.status is OutreachStatus.FAILED

    async def test_a_full_day_reschedules_at_send_time(self, h: Harness) -> None:
        first, second = await h.scheduled(), await h.scheduled()
        await h.db.execute(update(OutreachDraft).values(scheduled_for=NOW + timedelta(minutes=5)))

        report = await h.send(at=NOW + timedelta(minutes=6), cap=1)

        assert sorted(report.outcomes.values()) == [SendOutcome.RESCHEDULED, SendOutcome.SENT]
        [moved] = [first if report.outcomes[first.id] is SendOutcome.RESCHEDULED else second]
        await h.db.refresh(moved)
        assert moved.status is OutreachStatus.SCHEDULED
        assert moved.scheduled_for is not None
        local = moved.scheduled_for.astimezone(prefs().zone)
        assert (local.date().isoformat(), local.hour) == ("2026-10-21", 9)
        assert len(h.gmail.sent) == 1

    async def test_without_the_send_scope_nothing_is_sent_and_the_user_is_told(
        self, h: Harness
    ) -> None:
        await h.db.execute(update(OAuthCredential).values(scopes=[SCOPES[0]]))
        draft = await h.scheduled()

        report = await h.send()
        await h.send(at=LATER + timedelta(minutes=5))

        assert report.blocked is not None
        assert "from Settings in the dashboard" in report.blocked
        assert h.gmail.sent == []
        [note] = await h.notes(NotificationKind.OUTREACH_ATTENTION)
        assert "from Settings in the dashboard" in note.payload["reason"]
        await h.db.refresh(draft)
        assert draft.status is OutreachStatus.SCHEDULED

    async def test_an_address_marked_invalid_since_approval_is_not_mailed(self, h: Harness) -> None:
        s = await setup(h.db)
        draft = await h.scheduled(s)
        s.contact.email_status = EmailStatus.INVALID
        await h.db.flush()

        assert (await h.send()).outcomes == {draft.id: SendOutcome.CANCELLED}
        assert h.gmail.sent == []

    async def test_a_draft_that_cannot_become_an_email_does_not_hold_up_the_rest(
        self, h: Harness
    ) -> None:
        broken = await setup(h.db)
        bad = await h.scheduled(broken)
        good = await h.scheduled()
        bad.to_email = broken.contact.email = "ada@acme.dev\nBcc: eve@example.test"
        good.subject = "Backend Engineer\napplication"
        await h.db.execute(update(OutreachDraft).values(scheduled_for=LATER))
        await h.db.flush()

        report = await h.send(at=LATER + timedelta(minutes=1))

        assert report.outcomes == {bad.id: SendOutcome.CANCELLED, good.id: SendOutcome.SENT}
        [(sent, _)] = h.gmail.sent
        assert sent["Subject"] == "Backend Engineer application"
        [note] = await h.notes(NotificationKind.OUTREACH_ATTENTION)
        assert "can't be built" in note.payload["reason"]


async def test_two_workers_sending_at_once_send_each_email_once_within_the_cap(
    committed: async_sessionmaker[AsyncSession], config: Settings, master: MasterResume
) -> None:
    gmail = FakeGmail()
    async with committed() as session, session.begin():
        await connect_gmail(session)
        # Drafting opens sessions of its own, which have to see this one's setup.
        joined = async_sessionmaker(
            bind=await session.connection(),
            expire_on_commit=False,
            join_transaction_mode="create_savepoint",
        )
        harness = Harness(session, joined, config, master, gmail)
        ids = [(await harness.scheduled()).id for _ in range(3)]
        await session.execute(update(OutreachDraft).values(scheduled_for=LATER))

    async def run() -> outreach.SendReport:
        return await send_due_emails(
            committed, gmail, prefs=prefs(cap=2), now=LATER + timedelta(minutes=1)
        )

    reports = await asyncio.gather(run(), run(), run())

    assert len(gmail.sent) == 2
    sent = [i for r in reports for i, o in r.outcomes.items() if o is SendOutcome.SENT]
    assert len(sent) == len(set(sent)) == 2
    async with committed() as session:
        statuses = await session.scalars(
            select(OutreachDraft.status).where(OutreachDraft.id.in_(ids))
        )
        assert sorted(statuses) == sorted(
            [OutreachStatus.SENT, OutreachStatus.SENT, OutreachStatus.SCHEDULED]
        )


def message(**headers: str) -> ThreadMessage:
    return incoming(**headers)


@pytest.mark.parametrize(
    ("msg", "verdict"),
    [
        (message(), "reply"),
        (message(Auto_Submitted="auto-replied"), "auto_reply"),
        (message(Auto_Submitted="no"), "reply"),
        (message(subject="Out of Office: back Monday"), "auto_reply"),
        (message(subject="Automatic reply: Backend Engineer"), "auto_reply"),
        (message(X_Autoreply="yes"), "auto_reply"),
        (message(Precedence="bulk"), "auto_reply"),
        (message(sender="Mail Delivery Subsystem <mailer-daemon@googlemail.com>"), "bounce"),
        (message(sender="postmaster@acme.dev", subject="Undeliverable: Hi"), "bounce"),
        (
            message(Content_Type='multipart/report; report-type="delivery-status"; boundary=x'),
            "bounce",
        ),
        (message(subject="Delivery Status Notification (Failure)"), "bounce"),
    ],
)
def test_thread_messages_are_classified(msg: ThreadMessage, verdict: str) -> None:
    assert classify_message(msg, ours=set()) == verdict


def test_our_own_messages_are_never_replies() -> None:
    mine = message()
    assert classify_message(mine, ours={mine.id}) == "ours"
    sent = ThreadMessage(id="x", headers={}, labels=frozenset({"SENT"}))
    assert classify_message(sent, ours=set()) == "ours"


class TestReplies:
    async def sent(self, h: Harness) -> OutreachDraft:
        draft = await h.scheduled()
        await h.send()
        await h.db.refresh(draft)
        assert draft.gmail_thread_id is not None
        return draft

    async def test_a_reply_marks_the_thread_and_tells_the_user(self, h: Harness) -> None:
        draft = await self.sent(h)
        assert draft.gmail_thread_id is not None
        h.gmail.reply(draft.gmail_thread_id)

        report = await h.track(LATER + timedelta(hours=1))

        assert report.replied == [draft.gmail_thread_id]
        await h.db.refresh(draft)
        assert draft.status is OutreachStatus.REPLIED
        assert draft.replied_at is not None
        assert draft.rfc_message_id is not None
        contact = await h.db.get_one(Contact, draft.contact_id, populate_existing=True)
        assert contact.replied_at is not None
        [note] = await h.notes(NotificationKind.OUTREACH_REPLY)
        assert note.payload["contact"] == "Ada Lovelace"
        assert note.payload["snippet"].startswith("Thanks for reaching out")

    async def test_auto_replies_are_ignored(self, h: Harness) -> None:
        draft = await self.sent(h)
        assert draft.gmail_thread_id is not None
        h.gmail.reply(draft.gmail_thread_id, incoming(subject="Out of office"))
        h.gmail.reply(draft.gmail_thread_id, incoming(Auto_Submitted="auto-replied"))

        report = await h.track(LATER + timedelta(hours=1))

        assert (report.checked, report.replied) == (1, [])
        await h.db.refresh(draft)
        assert draft.status is OutreachStatus.SENT
        assert draft.thread_checked_at == LATER + timedelta(hours=1)
        assert await h.notes(NotificationKind.OUTREACH_REPLY) == []

    async def test_a_bounce_marks_the_address_invalid(self, h: Harness) -> None:
        draft = await self.sent(h)
        assert draft.gmail_thread_id is not None
        h.gmail.reply(draft.gmail_thread_id, incoming(sender="mailer-daemon@googlemail.com"))

        report = await h.track(LATER + timedelta(hours=1))

        assert report.bounced == [draft.gmail_thread_id]
        await h.db.refresh(draft)
        assert draft.status is OutreachStatus.BOUNCED
        contact = await h.db.get_one(Contact, draft.contact_id, populate_existing=True)
        assert contact.email_status is EmailStatus.INVALID
        [note] = await h.notes(NotificationKind.OUTREACH_ATTENTION)
        assert "bounced" in note.payload["reason"]

    async def test_threads_are_not_rechecked_within_the_interval(self, h: Harness) -> None:
        draft = await self.sent(h)
        # The send itself reads the thread once, for the Message-ID.
        assert h.gmail.thread_reads == [draft.gmail_thread_id]
        h.gmail.thread_reads.clear()
        await h.track(LATER + timedelta(minutes=1))
        await h.track(LATER + timedelta(minutes=10))
        assert h.gmail.thread_reads == [draft.gmail_thread_id]


class TestFollowUps:
    async def unanswered(self, h: Harness) -> tuple[OutreachDraft, datetime]:
        draft = await h.scheduled()
        await h.send()
        await h.db.refresh(draft)
        assert draft.sent_at is not None
        # Eight calendar days always holds five business days.
        due = draft.sent_at + timedelta(days=8)
        await h.track(due)
        return draft, due

    async def follow_up(self, h: Harness, at: datetime) -> list[uuid.UUID]:
        llm = FakeLLM({"Writing": [writing(FOLLOW_UP, "anything")]})
        drafted = await draft_due_follow_ups(
            h.sessions, llm=llm, master=h.master, settings=h.settings, prefs=prefs(), now=at
        )
        return drafted

    async def test_no_follow_up_before_the_business_days_pass(self, h: Harness) -> None:
        draft = await h.scheduled()
        await h.send()
        await h.db.refresh(draft)
        assert draft.sent_at is not None
        soon = draft.sent_at + timedelta(days=3)
        await h.track(soon)
        assert await due_follow_ups(h.db, prefs=prefs(), now=soon) == []

    async def test_one_follow_up_is_drafted_in_the_same_thread(self, h: Harness) -> None:
        original, due = await self.unanswered(h)

        [follow_up_id] = await self.follow_up(h, due)
        assert await self.follow_up(h, due + timedelta(days=1)) == []

        follow_up = await h.db.get_one(OutreachDraft, follow_up_id)
        assert follow_up.status is OutreachStatus.PENDING_REVIEW
        assert follow_up.kind is OutreachKind.FOLLOW_UP_EMAIL
        assert follow_up.follow_up_of_id == original.id
        assert follow_up.subject == "Re: Backend Engineer application"
        assert follow_up.gmail_thread_id == original.gmail_thread_id

    async def test_the_follow_up_is_sent_into_the_thread(self, h: Harness) -> None:
        original, due = await self.unanswered(h)
        [follow_up_id] = await self.follow_up(h, due)
        follow_up = await h.db.get_one(OutreachDraft, follow_up_id)
        [item] = await reviews_for(h.db, follow_up.id, ReviewStatus.PENDING)
        await resolve_review(h.db, item, ReviewStatus.APPROVED)
        await schedule_email(h.db, follow_up, prefs=prefs(), now=due, rng=random.Random(1))

        assert follow_up.scheduled_for is not None
        await h.send(at=follow_up.scheduled_for + timedelta(minutes=1))

        _, (message, thread) = h.gmail.sent
        await h.db.refresh(original)
        assert thread == original.gmail_thread_id
        assert message["In-Reply-To"] == original.rfc_message_id
        assert message["References"] == original.rfc_message_id
        assert message["Subject"] == "Re: Backend Engineer application"
        await h.db.refresh(follow_up)
        assert follow_up.status is OutreachStatus.SENT
        assert await due_follow_ups(h.db, prefs=prefs(), now=due + timedelta(days=30)) == []

    async def test_a_reply_cancels_the_pending_follow_up(self, h: Harness) -> None:
        original, due = await self.unanswered(h)
        [follow_up_id] = await self.follow_up(h, due)
        assert original.gmail_thread_id is not None
        h.gmail.reply(original.gmail_thread_id)

        await h.track(due + timedelta(hours=1))

        follow_up = await h.db.get_one(OutreachDraft, follow_up_id)
        assert follow_up.status is OutreachStatus.CANCELLED
        assert await reviews_for(h.db, follow_up.id, ReviewStatus.PENDING) == []

    async def test_a_reply_just_before_the_send_stops_it(self, h: Harness) -> None:
        original, due = await self.unanswered(h)
        [follow_up_id] = await self.follow_up(h, due)
        follow_up = await h.db.get_one(OutreachDraft, follow_up_id)
        [item] = await reviews_for(h.db, follow_up.id, ReviewStatus.PENDING)
        await resolve_review(h.db, item, ReviewStatus.APPROVED)
        await schedule_email(h.db, follow_up, prefs=prefs(), now=due, rng=random.Random(1))
        assert original.gmail_thread_id is not None
        assert follow_up.scheduled_for is not None
        # Inside the recheck interval, so only the send's own check can see it.
        h.gmail.reply(original.gmail_thread_id)

        await h.send(at=follow_up.scheduled_for + timedelta(minutes=1))

        assert len(h.gmail.sent) == 1
        await h.db.refresh(follow_up)
        assert follow_up.status is OutreachStatus.CANCELLED

    async def approved_follow_up(self, h: Harness) -> tuple[OutreachDraft, OutreachDraft, datetime]:
        original, due = await self.unanswered(h)
        [follow_up_id] = await self.follow_up(h, due)
        follow_up = await h.db.get_one(OutreachDraft, follow_up_id)
        [item] = await reviews_for(h.db, follow_up.id, ReviewStatus.PENDING)
        await resolve_review(h.db, item, ReviewStatus.APPROVED)
        await schedule_email(h.db, follow_up, prefs=prefs(), now=due, rng=random.Random(1))
        assert follow_up.scheduled_for is not None
        return original, follow_up, follow_up.scheduled_for + timedelta(minutes=1)

    async def test_a_thread_that_cant_be_read_holds_the_follow_up(self, h: Harness) -> None:
        original, follow_up, at = await self.approved_follow_up(h)
        assert original.gmail_thread_id is not None
        h.gmail.broken_threads.add(original.gmail_thread_id)

        report = await h.send(at=at)

        assert report.outcomes == {follow_up.id: SendOutcome.RESCHEDULED}
        assert len(h.gmail.sent) == 1
        await h.db.refresh(follow_up)
        assert follow_up.status is OutreachStatus.SCHEDULED
        assert follow_up.scheduled_for is not None
        assert follow_up.scheduled_for > at

    async def test_a_failed_mailbox_search_holds_the_follow_up(self, h: Harness) -> None:
        _, follow_up, at = await self.approved_follow_up(h)
        h.gmail.search_fails = True

        assert (await h.send(at=at)).outcomes == {follow_up.id: SendOutcome.RESCHEDULED}
        assert len(h.gmail.sent) == 1

    async def test_a_bounce_in_another_thread_stops_the_follow_up(self, h: Harness) -> None:
        original, follow_up, at = await self.approved_follow_up(h)
        h.gmail.found["mailer-daemon"] = ["dsn-1"]

        assert (await h.send(at=at)).outcomes == {follow_up.id: SendOutcome.CANCELLED}
        assert len(h.gmail.sent) == 1
        contact = await h.db.get_one(Contact, original.contact_id, populate_existing=True)
        assert contact.email_status is EmailStatus.INVALID
        assert "email_bounced" in await kinds(h.db, contact.id)
        [search, *_] = h.gmail.searches
        assert '"ada@acme.dev"' in search

    async def test_a_reply_in_a_new_thread_stops_the_follow_up(self, h: Harness) -> None:
        _, follow_up, at = await self.approved_follow_up(h)
        h.gmail.found["from:ada@acme.dev"] = ["fresh-1"]

        assert (await h.send(at=at)).outcomes == {follow_up.id: SendOutcome.CANCELLED}
        assert len(h.gmail.sent) == 1
        [note] = await h.notes(NotificationKind.OUTREACH_ATTENTION)
        assert "outside the thread" in note.payload["reason"]

    async def test_an_out_of_office_reply_doesnt_stop_the_follow_up(self, h: Harness) -> None:
        original, follow_up, at = await self.approved_follow_up(h)
        assert original.gmail_thread_id is not None
        away = incoming(subject="Out of office: back Monday")
        h.gmail.reply(original.gmail_thread_id, away)
        # The mailbox search finds it too, but it's in the thread, where it was already judged.
        h.gmail.found["from:ada@acme.dev"] = [away.id]

        assert (await h.send(at=at)).outcomes == {follow_up.id: SendOutcome.SENT}

    async def test_an_answer_in_another_thread_means_no_follow_up(self, h: Harness) -> None:
        original, due = await self.unanswered(h)
        contact = await h.db.get_one(Contact, original.contact_id)
        assert original.sent_at is not None
        # Ada answered the email about a different application.
        contact.replied_at = original.sent_at + timedelta(days=1)
        await h.db.flush()

        assert await due_follow_ups(h.db, prefs=prefs(), now=due) == []

    async def test_a_follow_ups_subject_stays_the_threads(self, h: Harness) -> None:
        original, due = await self.unanswered(h)
        [follow_up_id] = await self.follow_up(h, due)
        follow_up = await h.db.get_one(OutreachDraft, follow_up_id)

        await edit_draft(
            h.db,
            follow_up,
            subject="A brand new subject",
            body=FOLLOW_UP,
            master=h.master,
            settings=h.settings,
            note_chars=NOTE_CHARS,
        )

        assert follow_up.subject == "Re: Backend Engineer application"
        assert follow_up.to_email == original.to_email == "ada@acme.dev"


class TestSendTiming:
    async def test_a_catch_up_run_at_night_sends_nothing(self, h: Harness) -> None:
        draft = await h.scheduled()
        # The worker was down all afternoon and comes back at 11pm.
        night = datetime(2026, 10, 21, 3, tzinfo=UTC)

        report = await h.send(at=night)

        assert report.outcomes == {draft.id: SendOutcome.RESCHEDULED}
        assert h.gmail.sent == []
        await h.db.refresh(draft)
        assert draft.scheduled_for is not None
        local = draft.scheduled_for.astimezone(prefs().zone)
        assert (local.date().isoformat(), local.hour) == ("2026-10-21", 9)
        [moved] = [e for e in await events_for(h.db, draft.id) if e.kind == "rescheduled"]
        assert moved.payload["reason"] == "outside working hours"

    async def test_a_long_missed_slot_gets_a_new_one(self, h: Harness) -> None:
        draft = await h.scheduled()
        assert draft.scheduled_for is not None
        late = draft.scheduled_for + timedelta(minutes=40)

        assert (await h.send(at=late)).outcomes == {draft.id: SendOutcome.RESCHEDULED}
        await h.db.refresh(draft)
        assert draft.scheduled_for > late

    async def test_an_address_changed_after_approval_is_not_mailed(self, h: Harness) -> None:
        s = await setup(h.db)
        draft = await h.scheduled(s)
        s.contact.email = "someone.else@acme.dev"
        await h.db.flush()

        assert (await h.send()).outcomes == {draft.id: SendOutcome.CANCELLED}
        assert h.gmail.sent == []
        [note] = await h.notes(NotificationKind.OUTREACH_ATTENTION)
        assert "changed" in note.payload["reason"]

    async def test_the_message_id_is_kept_right_after_sending(self, h: Harness) -> None:
        draft = await h.scheduled()
        await h.send()
        await h.db.refresh(draft)
        assert draft.rfc_message_id is not None
        assert draft.rfc_message_id.startswith("<sent-")


CHECK_IN = (
    "Hi Ada,\n\nYou asked me to get back in touch about the summer session. At Cobalt Labs I "
    "built a rate-limiting service in Go backed by Redis.\n\nShould I apply now?\n\nJordan"
)
CHECK_IN_NOTE = "Ada said to apply for the June 2027 session and email her around March."


def later_from(
    db: AsyncSession, app: Application, contact: Contact, *, recorded_before: bool = False
) -> None:
    payload = {"sender": "Ada@acme.dev", "gmail_id": "l1"}
    # Older events name only the sender.
    if not recorded_before:
        payload["contact_id"] = str(contact.id)
    record_event(db, EntityType.APPLICATION, app.id, "later_from_email", payload)


class TestCheckIns:
    async def check_in(self, h: Harness, at: datetime) -> tuple[list[uuid.UUID], FakeLLM]:
        llm = FakeLLM({"Writing": [writing(CHECK_IN, "Checking back in")]})
        drafted = await draft_due_check_ins(
            h.sessions, llm=llm, master=h.master, settings=h.settings, prefs=prefs(), now=at
        )
        return drafted, llm

    async def test_the_check_in_is_drafted_on_the_day_they_gave(self, h: Harness) -> None:
        s = await setup(h.db, check_in_on=date(2026, 10, 21), check_in_note=CHECK_IN_NOTE)
        s.app.status = ApplicationStatus.SUBMITTED
        s.app.submitted_at = NOW - timedelta(days=30)
        later_from(h.db, s.app, s.contact)
        await h.db.flush()
        # Still the 20th in New York.
        evening = datetime(2026, 10, 21, 2, tzinfo=UTC)
        assert await due_check_ins(h.db, prefs=prefs(), now=evening) == []
        assert (await self.check_in(h, evening))[0] == []

        [draft_id], llm = await self.check_in(h, NOW + timedelta(days=1))

        draft = await h.db.get_one(OutreachDraft, draft_id)
        assert (draft.kind, draft.status) == (
            OutreachKind.CHECK_IN_EMAIL,
            OutreachStatus.PENDING_REVIEW,
        )
        assert (draft.to_email, draft.application_id) == ("ada@acme.dev", s.app.id)
        assert draft.subject == "Checking back in"
        [call] = llm.calls
        assert CHECK_IN_NOTE in call.messages[0]["content"]
        assert 'source="their earlier email"' in call.messages[0]["content"]
        contact = await h.db.get_one(Contact, s.contact.id, populate_existing=True)
        assert (contact.check_in_on, contact.check_in_note) == (None, CHECK_IN_NOTE)
        [note] = await h.notes(NotificationKind.OUTREACH_ATTENTION)
        assert "get back in touch with Ada Lovelace" in note.payload["reason"]
        assert note.payload["draft_id"] == str(draft.id)
        # Drafted once; the date is used up.
        assert (await self.check_in(h, NOW + timedelta(days=2)))[0] == []

    @pytest.mark.parametrize("recorded_before", [False, True])
    async def test_the_check_in_is_about_the_role_their_email_was_about(
        self, h: Harness, recorded_before: bool
    ) -> None:
        s = await setup(h.db, check_in_on=date(2026, 10, 21), check_in_note=CHECK_IN_NOTE)
        s.app.status = ApplicationStatus.SUBMITTED
        s.app.submitted_at = NOW - timedelta(days=30)
        later_from(h.db, s.app, s.contact, recorded_before=recorded_before)
        job = await make_job(h.db, "Data Engineer", company=s.company)
        newer = await make_application(h.db, job, ApplicationStatus.SUBMITTED)
        newer.submitted_at = NOW - timedelta(days=2)
        await h.db.flush()

        [draft_id], _ = await self.check_in(h, NOW + timedelta(days=1))

        draft = await h.db.get_one(OutreachDraft, draft_id)
        assert draft.application_id == s.app.id

    async def test_a_check_in_from_an_email_about_no_known_role_names_none(
        self, h: Harness
    ) -> None:
        s = await setup(h.db, check_in_on=date(2026, 10, 21), check_in_note=CHECK_IN_NOTE)
        s.app.status = ApplicationStatus.SUBMITTED
        s.app.submitted_at = NOW - timedelta(days=30)
        await h.db.flush()

        [draft_id], _ = await self.check_in(h, NOW + timedelta(days=1))

        assert (await h.db.get_one(OutreachDraft, draft_id)).application_id is None

    async def test_a_check_in_needs_an_address(self, h: Harness) -> None:
        await setup(h.db, email=None, check_in_on=date(2026, 10, 1))
        await setup(h.db, email_status=EmailStatus.INVALID, check_in_on=date(2026, 10, 1))

        assert (await self.check_in(h, NOW))[0] == []
        assert await h.db.scalar(select(func.count()).select_from(OutreachDraft)) == 0

    async def test_check_ins_are_not_drafted_by_hand(self, h: Harness) -> None:
        with pytest.raises(CannotDraft, match="check-ins"):
            await h.draft(await setup(h.db), OutreachKind.CHECK_IN_EMAIL)


async def test_the_raw_message_gmail_gets_is_plain_text_with_reply_headers() -> None:
    draft = OutreachDraft(
        channel=OutreachChannel.EMAIL,
        subject="Re: Backend Engineer application",
        body="Hi Ada,\n\nFollowing up.\n\nJordan",
        to_email="ada@acme.dev",
        to_name="Ada Lovelace",
    )
    service = ThreadService()
    client = GmailClient(credentials(), service=service)

    await client.send(build_email(draft, in_reply_to="<m1@mail.gmail.com>"))

    raw = service.fake.sent[0]["raw"]
    parsed = message_from_bytes(base64.urlsafe_b64decode(raw + "=" * (-len(raw) % 4)))
    assert parsed.get_content_type() == "text/plain"
    assert not parsed.is_multipart()
    assert parsed["To"] == "Ada Lovelace <ada@acme.dev>"
    assert parsed["Subject"] == "Re: Backend Engineer application"
    assert parsed["In-Reply-To"] == parsed["References"] == "<m1@mail.gmail.com>"
    assert "Following up." in parsed.get_payload(decode=True).decode()
