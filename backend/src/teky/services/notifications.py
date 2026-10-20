import html
import uuid
from collections.abc import AsyncIterator, Sequence
from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from email.message import EmailMessage
from typing import Any, Protocol
from zoneinfo import ZoneInfo

import structlog
from sqlalchemy import ColumnElement, func, or_, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from teky.apply.profile import ProfileError, load_profile
from teky.config import Settings
from teky.db.models import Application, Company, Job, Notification, ReviewItem
from teky.domain.applications import ApplicationStatus
from teky.domain.clock import day_start
from teky.domain.enums import NotificationKind, NotificationStatus, ReviewKind, ReviewStatus
from teky.ingest.gmail import PROVIDER, GmailAuthError, GmailClient
from teky.ingest.service import open_gmail
from teky.ingest.tokens import TokenStoreError, has_token

log = structlog.get_logger()

MAX_ATTEMPTS = 6
_BACKOFF_CAP = timedelta(hours=1)
_DIGEST_LIST_LIMIT = 10
_BATCH_LIMIT = 50


@dataclass(frozen=True, slots=True)
class Message:
    subject: str
    text: str
    html: str


class Notifier(Protocol):
    async def send(self, message: Message) -> None: ...


class LogNotifier:
    """Stands in while Gmail was never connected, so notifications still show up in the
    worker log."""

    async def send(self, message: Message) -> None:
        # The body can quote answers from the application; the subject only names the job.
        log.info("notification", subject=message.subject)


class GmailNotifier:
    def __init__(self, gmail: GmailClient, to: str) -> None:
        self.gmail = gmail
        self.to = to

    async def send(self, message: Message) -> None:
        email = EmailMessage()
        # Gmail fills in From with the connected account.
        email["To"] = self.to
        email["Subject"] = message.subject
        email.set_content(message.text)
        email.add_alternative(message.html, subtype="html")
        await self.gmail.send(email)


def recipient(settings: Settings) -> str | None:
    if settings.notify_email:
        return settings.notify_email
    try:
        return load_profile(settings.profile_path).email
    except ProfileError:
        return None


@asynccontextmanager
async def open_notifier(
    sessionmaker: async_sessionmaker[AsyncSession], settings: Settings
) -> AsyncIterator[Notifier | None]:
    """How to send notifications right now. None means not now: Gmail is connected but
    unusable, or there's no one to send to, and what's due stays pending until that's fixed."""
    if settings.demo:
        yield LogNotifier()
        return
    async with sessionmaker() as session:
        connected = settings.secret_key is not None and await has_token(session, PROVIDER)
    if not connected:
        yield LogNotifier()
        return
    to = recipient(settings)
    if to is None:
        log.warning("notify.no_recipient")
        yield None
        return
    async with AsyncExitStack() as stack:
        try:
            gmail = await stack.enter_async_context(open_gmail(sessionmaker, settings))
        except (GmailAuthError, TokenStoreError) as exc:
            log.warning("notify.gmail_unavailable", error=str(exc))
            yield None
        else:
            yield GmailNotifier(gmail, to)


async def notify(
    session: AsyncSession,
    kind: NotificationKind,
    payload: dict[str, Any],
    *,
    available_at: datetime | None = None,
    dedupe_key: str | None = None,
) -> bool:
    """Queue a notification in the caller's transaction; False if its dedupe key was taken."""
    values: dict[str, Any] = {"kind": kind, "payload": payload, "dedupe_key": dedupe_key}
    if available_at is not None:
        values["available_at"] = available_at
    inserted = await session.scalar(
        insert(Notification)
        .values(**values)
        .on_conflict_do_nothing(index_elements=[Notification.dedupe_key])
        .returning(Notification.id)
    )
    return inserted is not None


def backoff(attempts: int) -> timedelta:
    return min(timedelta(minutes=2 ** (attempts - 1)), _BACKOFF_CAP)


@dataclass(slots=True)
class DispatchReport:
    # Notifications, not emails: several alerts can share one.
    sent: int = 0
    retrying: int = 0
    failed: int = 0
    emails: int = 0


def _ready(now: datetime) -> ColumnElement[bool]:
    return (Notification.status == NotificationStatus.PENDING) & (Notification.available_at <= now)


def _settled(now: datetime, window: timedelta) -> ColumnElement[bool]:
    # A digest goes when it's due. Alerts wait until the first of them is `window` old, so a
    # burst (an ingest run's worth of failures, say) lands in one email instead of ten.
    return or_(
        Notification.kind == NotificationKind.DIGEST, Notification.created_at <= now - window
    )


def batch_window(settings: Settings) -> timedelta:
    return timedelta(minutes=settings.notify_batch_minutes)


async def has_due(
    session: AsyncSession, now: datetime | None = None, *, window: timedelta = timedelta(0)
) -> bool:
    now = now or datetime.now(UTC)
    due = await session.scalar(
        select(Notification.id).where(_ready(now), _settled(now, window)).limit(1)
    )
    return due is not None


async def _next_batch(
    session: AsyncSession, now: datetime, window: timedelta
) -> list[Notification]:
    # Held with SKIP LOCKED so a second worker takes other rows; every row is sent at most once
    # per transaction, and marked sent in the same one.
    digest = await session.scalar(
        select(Notification)
        .where(_ready(now), Notification.kind == NotificationKind.DIGEST)
        .order_by(Notification.available_at, Notification.id)
        .limit(1)
        .with_for_update(skip_locked=True)
    )
    if digest is not None:
        return [digest]
    alerts = list(
        await session.scalars(
            select(Notification)
            .where(_ready(now), Notification.kind != NotificationKind.DIGEST)
            .order_by(Notification.created_at, Notification.id)
            .limit(_BATCH_LIMIT)
            .with_for_update(skip_locked=True)
        )
    )
    if not alerts or alerts[0].created_at > now - window:
        return []
    return alerts


async def dispatch_notifications(
    sessionmaker: async_sessionmaker[AsyncSession],
    notifier: Notifier,
    *,
    settings: Settings,
    limit: int = 50,
    now: datetime | None = None,
) -> DispatchReport:
    report = DispatchReport()
    now = now or datetime.now(UTC)
    window = batch_window(settings)
    for _ in range(limit):
        # One email per transaction: a digest, or every alert that has settled.
        async with sessionmaker() as session, session.begin():
            batch = await _next_batch(session, now, window)
            if not batch:
                break
            ready: list[Notification] = []
            messages: list[Message] = []
            for note in batch:
                note.attempts += 1
                try:
                    async with session.begin_nested():
                        messages.append(await render(session, note, settings))
                except Exception as exc:
                    # One bad payload must not hold back the alerts batched with it.
                    _failed(note, exc, now, report)
                else:
                    ready.append(note)
            if not ready:
                continue
            try:
                await notifier.send(combine(messages, settings))
            except Exception as exc:
                for note in ready:
                    _failed(note, exc, now, report)
            else:
                sent_at = datetime.now(UTC)
                for note in ready:
                    note.status = NotificationStatus.SENT
                    note.sent_at = sent_at
                    note.last_error = None
                report.sent += len(ready)
                report.emails += 1
    return report


def _failed(note: Notification, exc: Exception, now: datetime, report: DispatchReport) -> None:
    note.last_error = f"{type(exc).__name__}: {exc}"
    if note.attempts >= MAX_ATTEMPTS:
        note.status = NotificationStatus.FAILED
        report.failed += 1
        log.exception("notify.gave_up", notification_id=str(note.id))
    else:
        note.available_at = now + backoff(note.attempts)
        report.retrying += 1
        log.warning("notify.retrying", notification_id=str(note.id), error=str(exc))


def combine(messages: Sequence[Message], settings: Settings) -> Message:
    if len(messages) == 1:
        return messages[0]
    link = f"{settings.web_origin.rstrip('/')}/review"
    text = [f"{len(messages)} things came up in Teky.", ""]
    body = [f"<p>{len(messages)} things came up in Teky.</p>"]
    for number, message in enumerate(messages, 1):
        text += [f"{number}. {message.subject}", "", message.text.rstrip(), ""]
        body.append(f"<h3>{number}. {html.escape(message.subject)}</h3>{message.html}<hr>")
    text.append(f"Review queue: {link}")
    body.append(f'<p><a href="{html.escape(link)}">Open the review queue</a></p>')
    return Message(
        subject=f"Teky: {len(messages)} things need you",
        text="\n".join(text) + "\n",
        html="\n".join(body),
    )


def application_link(settings: Settings, application_id: uuid.UUID | str) -> str:
    return f"{settings.web_origin.rstrip('/')}/applications/{application_id}"


async def render(session: AsyncSession, note: Notification, settings: Settings) -> Message:
    match note.kind:
        case NotificationKind.NEEDS_HUMAN:
            return await _render_needs_human(session, note.payload, settings)
        case NotificationKind.DIGEST:
            return render_digest(note.payload, settings)
        case NotificationKind.OUTREACH_REPLY:
            return render_outreach_reply(note.payload, settings)
        case NotificationKind.OUTREACH_ATTENTION:
            return render_outreach_attention(note.payload, settings)
        case NotificationKind.GMAIL_EXPIRING:
            return render_gmail_expiring(note.payload, settings)


def outreach_link(settings: Settings) -> str:
    return f"{settings.web_origin.rstrip('/')}/outreach"


def render_outreach_reply(payload: dict[str, Any], settings: Settings) -> Message:
    who = payload.get("contact") or payload.get("from") or "Someone"
    subject = payload.get("subject") or "your email"
    snippet = payload.get("snippet") or ""
    link = outreach_link(settings)
    text = (
        f"{who} replied to {subject}.\n\n{snippet}\n\nFollow-ups for this thread are off.\n{link}\n"
    )
    body = (
        f"<p><b>{html.escape(who)}</b> replied to {html.escape(subject)}.</p>"
        f"<blockquote>{html.escape(snippet)}</blockquote>"
        "<p>Follow-ups for this thread are off.</p>"
        f'<p><a href="{html.escape(link)}">Open outreach</a></p>'
    )
    return Message(subject=f"Reply from {who}", text=text, html=body)


def render_outreach_attention(payload: dict[str, Any], settings: Settings) -> Message:
    reason = payload.get("reason") or "no reason given"
    link = outreach_link(settings)
    text = f"Outreach needs you: {reason}\n\n{link}\n"
    body = (
        f"<p>Outreach needs you: {html.escape(reason)}</p>"
        f'<p><a href="{html.escape(link)}">Open outreach</a></p>'
    )
    return Message(subject="Teky outreach needs you", text=text, html=body)


RECONNECT_COMMAND = "cd ~/teky/backend && uv run teky auth gmail"


def render_gmail_expiring(payload: dict[str, Any], settings: Settings) -> Message:
    at = datetime.fromisoformat(payload["expires_at"]).astimezone(UTC)
    expires = f"{at:%a %b} {at.day}, {at:%H:%M} UTC"
    link = f"{settings.web_origin.rstrip('/')}/settings"
    text = (
        f"Google stops letting Teky into Gmail around {expires}, when the token from your last "
        "`teky auth gmail` runs out. Until you reconnect, alerts aren't read and no outreach or "
        "notification goes out.\n\n"
        f"Reconnect from the machine Teky runs on:\n\n    {RECONNECT_COMMAND}\n\n{link}\n"
    )
    body = (
        f"<p>Google stops letting Teky into Gmail around <b>{html.escape(expires)}</b>, when the "
        "token from your last <code>teky auth gmail</code> runs out. Until you reconnect, alerts "
        "aren't read and no outreach or notification goes out.</p>"
        "<p>Reconnect from the machine Teky runs on:</p>"
        f"<pre>{html.escape(RECONNECT_COMMAND)}</pre>"
        f'<p><a href="{html.escape(link)}">Open settings</a></p>'
    )
    return Message(subject="Teky: Gmail access expires tomorrow", text=text, html=body)


async def _render_needs_human(
    session: AsyncSession, payload: dict[str, Any], settings: Settings
) -> Message:
    app_id = payload["application_id"]
    row = (
        await session.execute(
            select(Job.title, Company.name)
            .join(Application, Application.job_id == Job.id)
            .join(Company, Job.company_id == Company.id)
            .where(Application.id == uuid.UUID(app_id))
        )
    ).first()
    title, company = row if row is not None else ("an application", "unknown company")
    reason = payload.get("reason") or "no reason given"
    link = application_link(settings, app_id)
    text = f"{title} at {company} needs you.\n\nWhy: {reason}\n\nOpen it: {link}\n"
    body = (
        f"<p><b>{html.escape(title)}</b> at {html.escape(company)} needs you.</p>"
        f"<p>Why: {html.escape(reason)}</p>"
        f'<p><a href="{html.escape(link)}">Open the application</a></p>'
    )
    return Message(subject=f"Teky needs you: {title} at {company}", text=text, html=body)


def _app_item(app: Application, title: str, company: str) -> dict[str, Any]:
    return {"application_id": str(app.id), "title": title, "company": company}


async def build_digest(
    session: AsyncSession, *, day_start: datetime, now: datetime
) -> dict[str, Any]:
    """What the digest says, frozen when it's scheduled so a retry sends the same thing."""
    with_job = (
        select(Application, Job.title, Company.name)
        .join(Job, Application.job_id == Job.id)
        .join(Company, Job.company_id == Company.id)
    )
    pending = await session.execute(
        with_job.join(ReviewItem, ReviewItem.subject_id == Application.id)
        .where(ReviewItem.status == ReviewStatus.PENDING, ReviewItem.kind == ReviewKind.APPLICATION)
        .order_by(ReviewItem.created_at)
    )
    submitted = await session.execute(
        with_job.where(Application.submitted_at >= day_start).order_by(Application.submitted_at)
    )
    stuck = await session.execute(
        with_job.where(Application.status == ApplicationStatus.NEEDS_HUMAN).order_by(
            Application.updated_at
        )
    )
    outreach = await session.scalar(
        select(func.count())
        .select_from(ReviewItem)
        .where(ReviewItem.status == ReviewStatus.PENDING, ReviewItem.kind == ReviewKind.OUTREACH)
    )
    since = now - timedelta(days=1)
    new_jobs = await session.scalar(
        select(func.count()).select_from(Job).where(Job.created_at >= since)
    )
    top_jobs = await session.execute(
        select(Job.title, Company.name, Job.fit_score)
        .join(Company, Job.company_id == Company.id)
        .where(Job.created_at >= since, Job.fit_score.is_not(None))
        .order_by(Job.fit_score.desc())
        .limit(5)
    )
    return {
        "date": day_start.date().isoformat(),
        "pending_reviews": [_app_item(*row) for row in pending],
        "pending_outreach": outreach or 0,
        "submitted_today": [_app_item(*row) for row in submitted],
        "needs_human": [
            _app_item(app, title, company) | {"reason": app.failure_reason}
            for app, title, company in stuck
        ],
        "new_jobs": new_jobs or 0,
        "top_new_jobs": [
            {"title": title, "company": company, "fit_score": score}
            for title, company, score in top_jobs
        ],
    }


async def schedule_digest(
    sessionmaker: async_sessionmaker[AsyncSession],
    *,
    settings: Settings,
    zone: ZoneInfo,
    now: datetime | None = None,
) -> bool:
    """Queue today's digest once the local digest hour comes; False if not due or already queued."""
    now = now or datetime.now(UTC)
    local = now.astimezone(zone)
    if local.hour != settings.digest_hour:
        return False
    async with sessionmaker() as session, session.begin():
        payload = await build_digest(session, day_start=day_start(now, zone), now=now)
        return await notify(
            session, NotificationKind.DIGEST, payload, dedupe_key=f"digest:{local.date()}"
        )


def _lines(
    items: Sequence[dict[str, Any]], settings: Settings, *, reason: bool = False
) -> tuple[list[str], list[str]]:
    text, rows = [], []
    for item in items[:_DIGEST_LIST_LIMIT]:
        link = application_link(settings, item["application_id"])
        why = f" ({item['reason']})" if reason and item.get("reason") else ""
        text.append(f"  - {item['title']} at {item['company']}{why}: {link}")
        rows.append(
            f'<li><a href="{html.escape(link)}">{html.escape(item["title"])}</a> at '
            f"{html.escape(item['company'])}{html.escape(why)}</li>"
        )
    if len(items) > _DIGEST_LIST_LIMIT:
        more = len(items) - _DIGEST_LIST_LIMIT
        text.append(f"  ...and {more} more")
        rows.append(f"<li>...and {more} more</li>")
    return text, rows


def render_digest(payload: dict[str, Any], settings: Settings) -> Message:
    sections = [
        ("Waiting for your review", payload["pending_reviews"], False),
        ("Needs you", payload["needs_human"], True),
        ("Submitted today", payload["submitted_today"], False),
    ]
    text: list[str] = [f"Teky digest for {payload['date']}", ""]
    body: list[str] = [f"<h2>Teky digest for {html.escape(payload['date'])}</h2>"]
    for heading, items, reason in sections:
        text.append(f"{heading}: {len(items)}")
        body.append(f"<h3>{heading}: {len(items)}</h3>")
        lines, rows = _lines(items, settings, reason=reason)
        text.extend(lines)
        if rows:
            body.append(f"<ul>{''.join(rows)}</ul>")
        text.append("")
    if payload["pending_outreach"]:
        text.append(f"Outreach drafts waiting: {payload['pending_outreach']}")
        body.append(f"<p>Outreach drafts waiting: {payload['pending_outreach']}</p>")
    text.append(f"New jobs in the last day: {payload['new_jobs']}")
    body.append(f"<h3>New jobs in the last day: {payload['new_jobs']}</h3>")
    if payload["top_new_jobs"]:
        rows = []
        for job in payload["top_new_jobs"]:
            text.append(f"  - {job['title']} at {job['company']} (fit {job['fit_score']:.2f})")
            rows.append(
                f"<li>{html.escape(job['title'])} at {html.escape(job['company'])} "
                f"(fit {job['fit_score']:.2f})</li>"
            )
        body.append(f"<ul>{''.join(rows)}</ul>")
    link = f"{settings.web_origin.rstrip('/')}/review"
    text += ["", f"Review queue: {link}"]
    body.append(f'<p><a href="{html.escape(link)}">Open the review queue</a></p>')
    waiting = len(payload["pending_reviews"]) + len(payload["needs_human"])
    return Message(
        subject=f"Teky digest: {waiting} waiting, {len(payload['submitted_today'])} submitted",
        text="\n".join(text) + "\n",
        html="\n".join(body),
    )
