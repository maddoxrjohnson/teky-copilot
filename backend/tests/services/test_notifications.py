from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from email.message import EmailMessage
from typing import Any
from zoneinfo import ZoneInfo

import pytest
from pydantic import SecretStr
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from teky.config import Settings
from teky.db.models import Notification
from teky.domain.applications import ApplicationStatus
from teky.domain.enums import (
    EntityType,
    NotificationKind,
    NotificationStatus,
    ReviewKind,
    ReviewStatus,
)
from teky.ingest.gmail import PROVIDER, SCOPES
from teky.ingest.tokens import TokenCipher, save_token
from teky.services.events import record_event
from teky.services.notifications import (
    MAX_ATTEMPTS,
    GmailNotifier,
    LogNotifier,
    Message,
    backoff,
    build_digest,
    dispatch_notifications,
    has_due,
    notify,
    open_notifier,
    recipient,
    render_digest,
    schedule_digest,
)
from teky.services.workflow import transition_application
from tests.factories import make_application, make_job, reviews_for
from tests.resume.canned import FIXTURES

pytestmark = pytest.mark.db

NOW = datetime(2026, 10, 20, 12, 0, tzinfo=UTC)


@dataclass
class Outbox:
    sent: list[Message] = field(default_factory=list)
    failures: int = 0

    async def send(self, message: Message) -> None:
        if self.failures:
            self.failures -= 1
            raise ConnectionError("gmail is down")
        self.sent.append(message)


@pytest.fixture
def sessions(db: AsyncSession) -> async_sessionmaker[AsyncSession]:
    return async_sessionmaker(
        bind=db.bind, expire_on_commit=False, join_transaction_mode="create_savepoint"
    )


async def pending(db: AsyncSession) -> list[Notification]:
    rows = await db.scalars(select(Notification).order_by(Notification.created_at))
    return list(rows)


async def test_needs_human_is_queued_in_the_same_transaction(db: AsyncSession) -> None:
    app = await make_application(db, status=ApplicationStatus.TAILORED)

    savepoint = await db.begin_nested()
    await transition_application(db, app, ApplicationStatus.NEEDS_HUMAN, reason="captcha")
    await savepoint.rollback()
    assert await pending(db) == []

    await db.refresh(app)
    await transition_application(db, app, ApplicationStatus.NEEDS_HUMAN, reason="captcha")
    [note] = await pending(db)
    assert note.kind is NotificationKind.NEEDS_HUMAN
    assert note.status is NotificationStatus.PENDING
    assert note.payload == {"application_id": str(app.id), "reason": "captcha", "from": "tailored"}


async def test_a_captcha_after_submit_is_queued_like_needs_human(
    db: AsyncSession, sessions: async_sessionmaker[AsyncSession], settings: Settings
) -> None:
    job = await make_job(db, "Platform Engineer", company="Lumen")
    app = await make_application(db, job, ApplicationStatus.SUBMITTING)

    await transition_application(db, app, ApplicationStatus.CAPTCHA, reason="solve it")

    assert app.failure_reason == "solve it"
    [item] = await reviews_for(db, app.id)
    assert (item.kind, item.status, item.reason) == (
        ReviewKind.NEEDS_HUMAN,
        ReviewStatus.PENDING,
        "solve it",
    )
    [note] = await pending(db)
    assert note.kind is NotificationKind.NEEDS_HUMAN
    assert note.payload == {
        "application_id": str(app.id),
        "reason": "solve it",
        "from": "submitting",
        "status": "captcha",
    }
    outbox = Outbox()
    await dispatch_notifications(
        sessions, outbox, settings=settings, now=note.created_at + timedelta(minutes=10)
    )
    [message] = outbox.sent
    assert message.subject == "Teky needs you (Captcha): Platform Engineer at Lumen"
    assert "Why: solve it" in message.text


async def test_stuck_again_for_the_same_reason_sends_no_second_alert(db: AsyncSession) -> None:
    app = await make_application(db, status=ApplicationStatus.TAILORED)

    await transition_application(db, app, ApplicationStatus.NEEDS_HUMAN, reason="captcha")
    await transition_application(db, app, ApplicationStatus.TAILORED)
    await transition_application(db, app, ApplicationStatus.NEEDS_HUMAN, reason="captcha")
    await transition_application(db, app, ApplicationStatus.TAILORED)
    await transition_application(db, app, ApplicationStatus.NEEDS_HUMAN, reason="login wall")

    assert [n.payload["reason"] for n in await pending(db)] == ["captcha", "login wall"]


async def test_other_moves_queue_nothing(db: AsyncSession) -> None:
    app = await make_application(db, status=ApplicationStatus.TAILORED)
    await transition_application(db, app, ApplicationStatus.PENDING_REVIEW)
    assert await pending(db) == []


async def test_a_practice_application_stuck_queues_no_email(db: AsyncSession) -> None:
    app = await make_application(db, status=ApplicationStatus.TAILORED, practice=True)
    await transition_application(db, app, ApplicationStatus.NEEDS_HUMAN, reason="captcha")
    assert await pending(db) == []


async def test_a_dedupe_key_keeps_a_notification_from_being_written_twice(
    db: AsyncSession,
) -> None:
    assert await notify(db, NotificationKind.DIGEST, {"n": 1}, dedupe_key="digest:x")
    assert not await notify(db, NotificationKind.DIGEST, {"n": 2}, dedupe_key="digest:x")
    [note] = await pending(db)
    assert note.payload == {"n": 1}


async def test_dispatch_sends_with_a_deep_link(
    db: AsyncSession, sessions: async_sessionmaker[AsyncSession], settings: Settings
) -> None:
    job = await make_job(db, "Platform Engineer", company="Lumen")
    app = await make_application(db, job, ApplicationStatus.TAILORED)
    await transition_application(db, app, ApplicationStatus.NEEDS_HUMAN, reason="login wall")
    outbox = Outbox()
    [note] = await pending(db)

    report = await dispatch_notifications(
        sessions, outbox, settings=settings, now=note.created_at + timedelta(minutes=10)
    )

    assert (report.sent, report.retrying, report.failed, report.emails) == (1, 0, 0, 1)
    [message] = outbox.sent
    assert message.subject == "Teky needs you: Platform Engineer at Lumen"
    link = f"{settings.web_origin}/applications/{app.id}"
    assert "Why: login wall" in message.text
    assert link in message.text
    assert f'href="{link}"' in message.html
    await db.refresh(note)
    assert note.status is NotificationStatus.SENT
    assert note.sent_at is not None
    assert note.attempts == 1


async def test_a_password_reset_says_where_the_new_password_is(
    db: AsyncSession, sessions: async_sessionmaker[AsyncSession], settings: Settings
) -> None:
    await notify(db, NotificationKind.ATS_PASSWORD_RESET, {"tenant": "initech.wd5.example.com"})
    outbox = Outbox()
    [note] = await pending(db)

    await dispatch_notifications(
        sessions, outbox, settings=settings, now=note.created_at + timedelta(minutes=10)
    )

    [message] = outbox.sent
    assert message.subject == "Teky reset your password on initech.wd5.example.com"
    assert "replaced your own old password" in message.text
    assert "Settings, Accounts Teky created" in message.text
    assert f'href="{settings.web_origin}/settings"' in message.html


async def test_a_failed_send_is_retried_with_backoff(
    db: AsyncSession, sessions: async_sessionmaker[AsyncSession], settings: Settings
) -> None:
    await notify(db, NotificationKind.DIGEST, digest_payload(), available_at=NOW)
    outbox = Outbox(failures=1)

    report = await dispatch_notifications(sessions, outbox, settings=settings, now=NOW)

    assert (report.sent, report.retrying) == (0, 1)
    [note] = await pending(db)
    await db.refresh(note)
    assert note.status is NotificationStatus.PENDING
    assert note.attempts == 1
    assert note.last_error == "ConnectionError: gmail is down"
    assert note.available_at == NOW + backoff(1)

    # Not due yet, so a run a moment later leaves it alone.
    report = await dispatch_notifications(sessions, outbox, settings=settings, now=NOW)
    assert (report.sent, report.retrying) == (0, 0)

    later = NOW + backoff(1)
    report = await dispatch_notifications(sessions, outbox, settings=settings, now=later)
    assert report.sent == 1
    await db.refresh(note)
    [sent] = await pending(db)
    assert sent.status is NotificationStatus.SENT
    assert sent.last_error is None


async def test_dispatch_gives_up_after_the_last_attempt(
    db: AsyncSession, sessions: async_sessionmaker[AsyncSession], settings: Settings
) -> None:
    await notify(db, NotificationKind.DIGEST, digest_payload(), available_at=NOW)
    outbox = Outbox(failures=MAX_ATTEMPTS)
    when = NOW
    for _ in range(MAX_ATTEMPTS):
        await dispatch_notifications(sessions, outbox, settings=settings, now=when)
        when += timedelta(hours=2)

    [note] = await pending(db)
    await db.refresh(note)
    assert note.status is NotificationStatus.FAILED
    assert note.attempts == MAX_ATTEMPTS
    assert outbox.sent == []


def test_backoff_doubles_up_to_an_hour() -> None:
    assert [backoff(n) for n in (1, 2, 3)] == [timedelta(minutes=m) for m in (1, 2, 4)]
    assert backoff(20) == timedelta(hours=1)


def digest_payload(**overrides: Any) -> dict[str, Any]:
    return {
        "date": "2026-10-20",
        "pending_reviews": [],
        "pending_outreach": 0,
        "submitted_today": [],
        "needs_human": [],
        "new_jobs": 0,
        "top_new_jobs": [],
    } | overrides


async def test_the_digest_lists_what_waits_and_what_went_out(db: AsyncSession) -> None:
    in_review = await make_application(
        db, await make_job(db, "Backend Engineer", company="Acme"), ApplicationStatus.TAILORED
    )
    await transition_application(db, in_review, ApplicationStatus.PENDING_REVIEW)
    stuck = await make_application(
        db, await make_job(db, "Data Engineer", company="Bolt"), ApplicationStatus.TAILORED
    )
    await transition_application(db, stuck, ApplicationStatus.NEEDS_HUMAN, reason="captcha")
    held = await make_application(
        db, await make_job(db, "QA Engineer", company="Cove"), ApplicationStatus.SUBMITTING
    )
    await transition_application(db, held, ApplicationStatus.CAPTCHA, reason="solve it")
    sent = await make_application(
        db, await make_job(db, "SRE", company="Core", fit_score=0.9), ApplicationStatus.SUBMITTED
    )
    sent.submitted_at = datetime.now(UTC)
    old = await make_application(db, status=ApplicationStatus.SUBMITTED)
    old.submitted_at = datetime.now(UTC) - timedelta(days=2)
    await db.flush()
    start = datetime.now(UTC) - timedelta(hours=1)

    payload = await build_digest(db, day_start=start, now=datetime.now(UTC))

    assert [i["title"] for i in payload["pending_reviews"]] == ["Backend Engineer"]
    # Both changed in one transaction, so their updated_at ties and the order is arbitrary.
    assert sorted(payload["needs_human"], key=lambda i: i["title"]) == [
        {"application_id": str(stuck.id), "title": "Data Engineer", "company": "Bolt"}
        | {"reason": "captcha", "status": "needs_human"},
        {"application_id": str(held.id), "title": "QA Engineer", "company": "Cove"}
        | {"reason": "solve it", "status": "captcha"},
    ]
    assert [i["application_id"] for i in payload["submitted_today"]] == [str(sent.id)]
    assert payload["new_jobs"] == 5
    assert payload["top_new_jobs"] == [{"title": "SRE", "company": "Core", "fit_score": 0.9}]


async def test_the_digest_sums_up_practice_runs_apart_from_real_work(db: AsyncSession) -> None:
    long_ago = datetime.now(UTC) - timedelta(days=3)
    reviewed = await make_application(db, status=ApplicationStatus.TAILORED, practice=True)
    await transition_application(db, reviewed, ApplicationStatus.PENDING_REVIEW)
    # Made days ago and prepared again today: it's today's practice all the same.
    reviewed.created_at = long_ago
    record_event(db, EntityType.APPLICATION, reviewed.id, "form_prepared", {})
    for reason in ("captcha", "login wall"):
        stuck = await make_application(db, status=ApplicationStatus.TAILORED, practice=True)
        await transition_application(db, stuck, ApplicationStatus.NEEDS_HUMAN, reason=reason)
        record_event(db, EntityType.APPLICATION, stuck.id, "prepare_failed", {})
        # Twice in a day is still one run's worth of practice.
        record_event(db, EntityType.APPLICATION, stuck.id, "prepare_failed", {})
    old = await make_application(db, status=ApplicationStatus.FAILED, practice=True)
    old_run = record_event(db, EntityType.APPLICATION, old.id, "form_prepared", {})
    await db.flush()
    old_run.created_at = long_ago
    await db.flush()

    payload = await build_digest(
        db, day_start=datetime.now(UTC) - timedelta(hours=1), now=datetime.now(UTC)
    )

    assert payload["pending_reviews"] == []
    assert payload["needs_human"] == []
    assert payload["practice"] == {"total": 3, "reached_review": 1, "needs_human": 2, "failed": 0}


async def test_the_digest_has_no_practice_line_without_practice_runs(db: AsyncSession) -> None:
    payload = await build_digest(db, day_start=datetime.now(UTC), now=datetime.now(UTC))
    assert payload["practice"]["total"] == 0


def test_the_digest_renders_practice_runs_only_when_there_were_some(settings: Settings) -> None:
    practice = {"total": 3, "reached_review": 1, "needs_human": 2, "failed": 0}
    message = render_digest(digest_payload(practice=practice), settings)
    assert (
        "Practice runs in the last day: 3 (1 reached review, 2 needed a person, 0 failed)"
        in message.text
    )
    assert "Practice runs in the last day: 3" in message.html

    quiet = render_digest(digest_payload(), settings)
    assert "Practice" not in quiet.text


def test_the_digest_labels_a_submit_a_captcha_stopped(settings: Settings) -> None:
    item = {"application_id": "a1", "title": "QA Engineer", "company": "Cove", "reason": "solve it"}
    payload = digest_payload(
        needs_human=[item | {"status": "captcha"}, item | {"application_id": "a2"}]
    )

    message = render_digest(payload, settings)

    assert "  - Captcha: QA Engineer at Cove (solve it)" in message.text
    assert message.text.count("Captcha:") == 1
    assert "<li>Captcha: <a" in message.html


def test_the_digest_renders_counts_and_links(settings: Settings) -> None:
    item = {"application_id": "a1", "title": "Backend <Engineer>", "company": "Acme"}
    payload = digest_payload(
        pending_reviews=[item],
        needs_human=[item | {"application_id": "a2", "reason": "captcha"}],
        new_jobs=3,
        top_new_jobs=[{"title": "SRE", "company": "Core", "fit_score": 0.91}],
        pending_outreach=2,
    )

    message = render_digest(payload, settings)

    assert message.subject == "Teky digest: 2 waiting, 0 submitted"
    assert "Waiting for your review: 1" in message.text
    assert f"{settings.web_origin}/applications/a1" in message.text
    assert "(captcha)" in message.text
    assert "Submitted today: 0" in message.text
    assert "Outreach drafts waiting: 2" in message.text
    assert "SRE at Core (fit 0.91)" in message.text
    assert "Backend &lt;Engineer&gt;" in message.html
    assert f'href="{settings.web_origin}/review"' in message.html


async def test_the_digest_is_scheduled_once_at_the_local_hour(
    db: AsyncSession, sessions: async_sessionmaker[AsyncSession], settings: Settings
) -> None:
    zone = ZoneInfo("America/New_York")
    at_eight = datetime(2026, 10, 20, 8, 5, tzinfo=zone)
    tuned = settings.model_copy(update={"digest_hour": 8})

    assert not await schedule_digest(
        sessions, settings=tuned, zone=zone, now=at_eight.replace(hour=7)
    )
    assert await schedule_digest(sessions, settings=tuned, zone=zone, now=at_eight)
    assert not await schedule_digest(sessions, settings=tuned, zone=zone, now=at_eight)

    [note] = await pending(db)
    assert note.kind is NotificationKind.DIGEST
    assert note.dedupe_key == "digest:2026-10-20"
    assert note.payload["date"] == "2026-10-20"
    assert note.payload["gmail_lapsed"] is False


def test_the_digest_says_gmail_was_paused(settings: Settings) -> None:
    assert "Gmail" not in render_digest(digest_payload(), settings).text

    message = render_digest(digest_payload(gmail_lapsed=True), settings)

    # Held while Gmail is out, so it's only ever read once Gmail is back.
    assert "Gmail was paused when this digest was made" in message.text
    assert "waited until Gmail was reconnected" in message.html


def test_notifications_go_to_the_configured_address_or_the_profile(settings: Settings) -> None:
    with_profile = settings.model_copy(update={"profile_path": FIXTURES / "profile.yaml"})
    assert recipient(with_profile) == "jordan.rivera@example.com"
    assert recipient(with_profile.model_copy(update={"notify_email": "me@x.dev"})) == "me@x.dev"
    missing = settings.model_copy(update={"profile_path": FIXTURES / "nope.yaml"})
    assert recipient(missing) is None


async def test_without_gmail_notifications_are_logged(
    sessions: async_sessionmaker[AsyncSession], settings: Settings
) -> None:
    configured = settings.model_copy(update={"notify_email": "me@x.dev", "secret_key": None})
    async with open_notifier(sessions, configured) as notifier:
        assert isinstance(notifier, LogNotifier)
    keyed = configured.model_copy(update={"secret_key": SecretStr("a long enough test key")})
    async with open_notifier(sessions, keyed) as notifier:
        assert isinstance(notifier, LogNotifier)


async def test_a_broken_gmail_connection_holds_notifications_back(
    db: AsyncSession, sessions: async_sessionmaker[AsyncSession], settings: Settings
) -> None:
    # Saved under another key, so loading it fails the way a rotated secret would.
    other = settings.model_copy(update={"secret_key": SecretStr("the old secret key, retired")})
    await save_token(db, TokenCipher(other), PROVIDER, "{}", ["scope"])
    configured = settings.model_copy(
        update={"notify_email": "me@x.dev", "secret_key": SecretStr("the new secret key, current")}
    )
    async with open_notifier(sessions, configured) as notifier:
        assert notifier is None
    nobody = configured.model_copy(
        update={"notify_email": None, "profile_path": FIXTURES / "nope.yaml"}
    )
    async with open_notifier(sessions, nobody) as notifier:
        assert notifier is None


async def test_read_only_gmail_only_logs_notifications(
    db: AsyncSession, sessions: async_sessionmaker[AsyncSession], settings: Settings
) -> None:
    keyed = settings.model_copy(
        update={
            "notify_email": "me@x.dev",
            "secret_key": SecretStr("a long enough test key"),
            "gmail_readonly": True,
        }
    )
    await save_token(db, TokenCipher(keyed), PROVIDER, "{}", list(SCOPES))
    async with open_notifier(sessions, keyed) as notifier:
        assert isinstance(notifier, LogNotifier)


async def test_the_log_stand_in_leaves_the_body_out(capsys: pytest.CaptureFixture[str]) -> None:
    await LogNotifier().send(Message(subject="Teky needs you", text="phone 555-0142", html=""))
    out = capsys.readouterr().out
    assert "Teky needs you" in out
    assert "555-0142" not in out


async def test_gmail_notifications_carry_text_and_html() -> None:
    @dataclass
    class FakeGmail:
        sent: list[EmailMessage] = field(default_factory=list)

        async def send(self, message: EmailMessage) -> str:
            self.sent.append(message)
            return "id"

    gmail = FakeGmail()
    notifier = GmailNotifier(gmail, "me@x.dev")  # type: ignore[arg-type]

    await notifier.send(Message(subject="Hi", text="plain body", html="<p>html body</p>"))

    [email] = gmail.sent
    assert (email["To"], email["Subject"]) == ("me@x.dev", "Hi")
    plain = email.get_body(("plain",))
    rich = email.get_body(("html",))
    assert plain is not None
    assert rich is not None
    assert "plain body" in plain.get_content()
    assert "<p>html body</p>" in rich.get_content()


async def alerts_at(db: AsyncSession, *created: datetime) -> list[Notification]:
    """A needs-you alert per time, each for an application of its own."""
    notes = []
    for number, at in enumerate(created):
        job = await make_job(db, f"Engineer {number}", company=f"Company {number}")
        app = await make_application(db, job, ApplicationStatus.TAILORED)
        await transition_application(db, app, ApplicationStatus.NEEDS_HUMAN, reason=f"why {number}")
        note = await db.scalar(
            select(Notification).where(Notification.payload["application_id"].astext == str(app.id))
        )
        assert note is not None
        note.created_at = note.available_at = at
        notes.append(note)
    await db.flush()
    return notes


async def test_alerts_close_together_go_out_as_one_email(
    db: AsyncSession, sessions: async_sessionmaker[AsyncSession], settings: Settings
) -> None:
    notes = await alerts_at(db, NOW, NOW + timedelta(minutes=3), NOW + timedelta(minutes=8))
    outbox = Outbox()

    # Until the first is ten minutes old, more may be on the way.
    early = NOW + timedelta(minutes=9)
    async with sessions() as session:
        assert not await has_due(session, early, window=timedelta(minutes=10))
    report = await dispatch_notifications(sessions, outbox, settings=settings, now=early)
    assert (report.sent, report.emails) == (0, 0)

    settled = NOW + timedelta(minutes=10)
    async with sessions() as session:
        assert await has_due(session, settled, window=timedelta(minutes=10))
    report = await dispatch_notifications(sessions, outbox, settings=settings, now=settled)

    assert (report.sent, report.emails) == (3, 1)
    [message] = outbox.sent
    assert message.subject == "Teky: 3 things need you"
    for number, note in enumerate(notes):
        link = f"{settings.web_origin}/applications/{note.payload['application_id']}"
        assert f"Engineer {number} at Company {number}" in message.text
        assert f"Why: why {number}" in message.text
        assert link in message.text
        assert f'href="{link}"' in message.html
    for note in notes:
        await db.refresh(note)
        assert (note.status, note.attempts) == (NotificationStatus.SENT, 1)

    # Sent once: a later run finds nothing.
    again = await dispatch_notifications(
        sessions, outbox, settings=settings, now=settled + timedelta(hours=1)
    )
    assert (again.sent, len(outbox.sent)) == (0, 1)


async def test_a_lone_alert_reads_as_before_once_it_settles(
    db: AsyncSession, sessions: async_sessionmaker[AsyncSession], settings: Settings
) -> None:
    await alerts_at(db, NOW)
    outbox = Outbox()

    await dispatch_notifications(
        sessions, outbox, settings=settings, now=NOW + timedelta(minutes=10)
    )

    [message] = outbox.sent
    assert message.subject == "Teky needs you: Engineer 0 at Company 0"


async def test_a_digest_is_never_held_back_or_merged_with_alerts(
    db: AsyncSession, sessions: async_sessionmaker[AsyncSession], settings: Settings
) -> None:
    await alerts_at(db, NOW)
    await notify(db, NotificationKind.DIGEST, digest_payload(), available_at=NOW)
    outbox = Outbox()

    report = await dispatch_notifications(sessions, outbox, settings=settings, now=NOW)

    assert (report.sent, report.emails) == (1, 1)
    [digest] = outbox.sent
    assert digest.subject.startswith("Teky digest")


async def test_a_failed_batch_retries_together(
    db: AsyncSession, sessions: async_sessionmaker[AsyncSession], settings: Settings
) -> None:
    notes = await alerts_at(db, NOW, NOW + timedelta(minutes=1))
    outbox = Outbox(failures=1)
    settled = NOW + timedelta(minutes=10)

    report = await dispatch_notifications(sessions, outbox, settings=settings, now=settled)

    assert (report.sent, report.retrying) == (0, 2)
    for note in notes:
        await db.refresh(note)
        assert note.status is NotificationStatus.PENDING
        assert note.available_at == settled + backoff(1)
    retry = await dispatch_notifications(
        sessions, outbox, settings=settings, now=settled + backoff(1)
    )
    assert (retry.sent, retry.emails) == (2, 1)


async def test_an_alert_that_cannot_render_does_not_hold_back_the_rest(
    db: AsyncSession, sessions: async_sessionmaker[AsyncSession], settings: Settings
) -> None:
    await alerts_at(db, NOW, NOW + timedelta(minutes=1))
    await notify(db, NotificationKind.GMAIL_EXPIRING, {}, available_at=NOW)
    broken = await db.scalar(
        select(Notification).where(Notification.kind == NotificationKind.GMAIL_EXPIRING)
    )
    assert broken is not None
    broken.created_at = NOW
    await db.flush()
    outbox = Outbox()

    report = await dispatch_notifications(
        sessions, outbox, settings=settings, now=NOW + timedelta(minutes=10)
    )

    assert (report.sent, report.emails, report.retrying) == (2, 1, 1)
    [message] = outbox.sent
    assert message.subject == "Teky: 2 things need you"
    await db.refresh(broken)
    assert broken.status is NotificationStatus.PENDING
    assert broken.last_error is not None
    assert "KeyError" in broken.last_error


async def test_no_window_sends_alerts_right_away(
    db: AsyncSession, sessions: async_sessionmaker[AsyncSession], settings: Settings
) -> None:
    await alerts_at(db, NOW)
    outbox = Outbox()
    eager = settings.model_copy(update={"notify_batch_minutes": 0})

    report = await dispatch_notifications(sessions, outbox, settings=eager, now=NOW)

    assert report.sent == 1


async def every_kind_of_alert(db: AsyncSession) -> list[Notification]:
    await alerts_at(db, NOW)
    await notify(
        db,
        NotificationKind.GMAIL_EXPIRING,
        {"expires_at": "2026-10-21T15:00:00+00:00", "alert_emails": True},
    )
    await notify(db, NotificationKind.ATS_PASSWORD_RESET, {"tenant": "initech.wd5.example.com"})
    await notify(
        db,
        NotificationKind.OUTREACH_REPLY,
        {"contact": "Pat Example", "subject": "Coffee chat", "snippet": "Sure, Tuesday?"},
    )
    await notify(db, NotificationKind.OUTREACH_ATTENTION, {"reason": "the send bounced"})
    return await pending(db)


async def test_digest_only_sends_no_alert_on_its_own(
    db: AsyncSession, sessions: async_sessionmaker[AsyncSession], settings: Settings
) -> None:
    notes = await every_kind_of_alert(db)
    quiet = settings.model_copy(update={"notify_digest_only": True})
    outbox = Outbox()
    later = datetime.now(UTC) + timedelta(hours=2)

    async with sessions() as session:
        assert not await has_due(session, later, digest_only=True)
    report = await dispatch_notifications(sessions, outbox, settings=quiet, now=later)

    assert (report.sent, report.emails, outbox.sent) == (0, 0, [])
    for note in notes:
        await db.refresh(note)
        assert (note.status, note.attempts) == (NotificationStatus.PENDING, 0)


async def test_digest_only_folds_alerts_into_the_next_digest(
    db: AsyncSession, sessions: async_sessionmaker[AsyncSession], settings: Settings
) -> None:
    notes = await every_kind_of_alert(db)
    quiet = settings.model_copy(update={"notify_digest_only": True, "digest_hour": 8})
    zone = ZoneInfo("America/New_York")
    outbox = Outbox()

    assert await schedule_digest(
        sessions, settings=quiet, zone=zone, now=datetime(2026, 10, 20, 8, 5, tzinfo=zone)
    )
    later = datetime.now(UTC) + timedelta(hours=2)
    report = await dispatch_notifications(sessions, outbox, settings=quiet, now=later)

    assert report.emails == 1
    [message] = outbox.sent
    assert message.subject.startswith("Teky digest")
    assert "Engineer 0 at Company 0 (why 0)" in message.text
    assert f"{settings.public_url}/api/gmail/connect" in message.text
    assert f'href="{settings.public_url}/api/gmail/connect"' in message.html
    assert "initech.wd5.example.com" in message.text
    assert "Pat Example replied to Coffee chat" in message.text
    assert "the send bounced" in message.text
    for note in notes:
        await db.refresh(note)
        assert note.status is NotificationStatus.SENT
        assert note.sent_at is not None

    # Delivered with the digest, so turning the setting off later doesn't send them again.
    again = await dispatch_notifications(sessions, outbox, settings=settings, now=later)
    assert (again.sent, len(outbox.sent)) == (0, 1)


async def test_without_digest_only_the_digest_carries_no_alerts(
    db: AsyncSession, sessions: async_sessionmaker[AsyncSession], settings: Settings
) -> None:
    await every_kind_of_alert(db)
    zone = ZoneInfo("America/New_York")
    tuned = settings.model_copy(update={"digest_hour": 8})

    assert await schedule_digest(
        sessions, settings=tuned, zone=zone, now=datetime(2026, 10, 20, 8, 5, tzinfo=zone)
    )

    digest = await db.scalar(
        select(Notification).where(Notification.kind == NotificationKind.DIGEST)
    )
    assert digest is not None
    assert "alerts" not in digest.payload
    assert "Reconnect" not in render_digest(digest.payload, settings).text


def test_a_held_alert_that_cannot_render_does_not_sink_the_digest(settings: Settings) -> None:
    alerts = [
        {"kind": "gmail_expiring", "payload": {}},
        {"kind": "something_new", "payload": {}},
        {"kind": "outreach_attention", "payload": {"reason": "the send bounced"}},
    ]

    message = render_digest(digest_payload(alerts=alerts), settings)

    assert message.text.count("Something else came up in Teky") == 2
    assert "Outreach needs you: the send bounced" in message.text


def test_a_held_gmail_alert_links_to_reconnecting_once(settings: Settings) -> None:
    alerts = [
        {"kind": "gmail_expiring", "payload": {"expires_at": "2026-10-21T15:00:00+00:00"}},
    ]

    message = render_digest(digest_payload(alerts=alerts), settings)

    assert message.html.count("Reconnect Gmail") == 1
    assert "Wed Oct 21, 15:00 UTC" in message.text
