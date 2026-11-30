import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

import structlog
from sqlalchemy import ColumnElement, or_, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from teky.config import Settings
from teky.db.models import Notification
from teky.domain.enums import NotificationKind, NotificationStatus
from teky.services.notifications.render import combine, render
from teky.services.notifications.transport import Message, Notifier

log = structlog.get_logger()

MAX_ATTEMPTS = 6
_BACKOFF_CAP = timedelta(hours=1)
_BATCH_LIMIT = 50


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
    session: AsyncSession,
    now: datetime | None = None,
    *,
    window: timedelta = timedelta(0),
    digest_only: bool = False,
) -> bool:
    now = now or datetime.now(UTC)
    settled = Notification.kind == NotificationKind.DIGEST if digest_only else _settled(now, window)
    due = await session.scalar(select(Notification.id).where(_ready(now), settled).limit(1))
    return due is not None


async def _next_batch(
    session: AsyncSession, now: datetime, window: timedelta, *, digest_only: bool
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
    if digest_only:
        return []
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
            batch = await _next_batch(session, now, window, digest_only=settings.notify_digest_only)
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
                    if note.kind is NotificationKind.DIGEST:
                        await _carried(session, note, sent_at)
                report.sent += len(ready)
                report.emails += 1
    return report


async def _carried(session: AsyncSession, digest: Notification, sent_at: datetime) -> None:
    # The alerts this digest told of count as sent, so they never go out again on their own.
    ids = [uuid.UUID(id) for id in digest.payload.get("alert_ids", [])]
    if ids:
        await session.execute(
            update(Notification)
            .where(Notification.id.in_(ids), Notification.status == NotificationStatus.PENDING)
            .values(status=NotificationStatus.SENT, sent_at=sent_at, last_error=None)
        )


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
