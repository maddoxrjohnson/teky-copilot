from collections.abc import Sequence
from datetime import date, datetime
from email.message import EmailMessage
from typing import Literal, Protocol
from zoneinfo import ZoneInfo

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from teky.db.models import OAuthCredential, OutreachDraft
from teky.domain.enums import NotificationKind
from teky.domain.outreach import OutreachStatus
from teky.ingest.gmail import LAPSED, PROVIDER, SEND_SCOPE, SentMessage, ThreadMessage
from teky.services.notifications import notify

EDITABLE = frozenset({OutreachStatus.DRAFT, OutreachStatus.PENDING_REVIEW})
_RECONNECT = "reconnect Gmail from Settings in the dashboard and allow sending"

Verdict = Literal["ours", "reply", "auto_reply", "bounce"]


class OutreachError(Exception):
    pass


class GmailSendBlocked(OutreachError):
    pass


class DraftLocked(OutreachError):
    pass


class CannotDraft(OutreachError):
    pass


class UnacknowledgedWarnings(OutreachError):
    def __init__(self, warnings: Sequence[str]) -> None:
        super().__init__(f"confirm these in the draft before approving: {'; '.join(warnings)}")
        self.extra = {"warnings": list(warnings)}


class OutreachMail(Protocol):
    async def send(self, message: EmailMessage, *, thread_id: str | None = None) -> SentMessage: ...
    async def get_thread(self, thread_id: str) -> list[ThreadMessage]: ...
    async def list_message_ids(self, query: str) -> list[str]: ...


async def send_blocker(session: AsyncSession) -> str | None:
    row = (
        await session.execute(
            select(OAuthCredential.scopes, OAuthCredential.expired_at).where(
                OAuthCredential.provider == PROVIDER
            )
        )
    ).first()
    if row is None:
        return (
            "Gmail isn't connected, so outreach email can't be sent; "
            "connect it from Settings in the dashboard"
        )
    scopes, expired_at = row
    if expired_at is not None:
        return LAPSED
    if SEND_SCOPE not in scopes:
        return f"the Gmail connection wasn't allowed to send mail; {_RECONNECT}"
    return None


def _local_day(moment: datetime, zone: ZoneInfo) -> date:
    return moment.astimezone(zone).date()


async def _attention(
    session: AsyncSession, draft: OutreachDraft | None, reason: str, *, dedupe_key: str | None
) -> None:
    payload = {"draft_id": str(draft.id) if draft else None, "reason": reason}
    await notify(session, NotificationKind.OUTREACH_ATTENTION, payload, dedupe_key=dedupe_key)
