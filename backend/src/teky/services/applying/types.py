import uuid
from collections.abc import Awaitable, Callable
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass
from datetime import datetime, timedelta
from enum import StrEnum
from pathlib import Path
from typing import Literal, Protocol

from playwright.async_api import Page

from teky.apply.adapters.base import Adapter
from teky.apply.answers.meaning import Meanings
from teky.apply.profile import Schema
from teky.config import Settings
from teky.db.models import Application
from teky.domain.applications import ApplicationStatus
from teky.llm.base import LLM
from teky.resume.models import MasterResume
from teky.services.security_codes import ORACLE_BUDGET_S

# A form can be (re)prepared from these; the stale form of one in review is replaced.
PREPARABLE = frozenset(
    {
        ApplicationStatus.TAILORED,
        ApplicationStatus.PENDING_REVIEW,
        ApplicationStatus.NEEDS_HUMAN,
        ApplicationStatus.CAPTCHA,
    }
)


# Answers can be edited while a person still has to approve them.
EDITABLE = frozenset(
    {ApplicationStatus.PENDING_REVIEW, ApplicationStatus.NEEDS_HUMAN, ApplicationStatus.CAPTCHA}
)


DRY_RUN_REASON = "dry run: ready to submit"


# Beyond the apply deadline, how long a submit may sit in flight before it's taken as dead.
_STUCK_AFTER = timedelta(minutes=10)


class Workspace(Protocol):
    """One application's browser page, as apply.browser.ApplySession gives it."""

    @property
    def page(self) -> Page: ...

    async def screenshot(self, name: str) -> Path: ...

    def untraced(self, *secrets: str) -> AbstractAsyncContextManager[None]:
        """Keeps what's typed and sent inside out of the session's trace."""
        ...

    async def retrace(self) -> None:
        """Picks the trace back up if what kept it off is gone from the page."""
        ...


OpenWorkspace = Callable[[uuid.UUID], AbstractAsyncContextManager[Workspace]]


# The security code an ATS emailed for a submit: (company, sent no earlier than) -> the code.
CodeSource = Callable[[str, datetime], Awaitable[str | None]]


# Asks the site to email a new code; when it was asked, or None where it couldn't be.
Resend = Callable[[], Awaitable[datetime | None]]

# The longest an emailed code is waited for (Oracle's two waits with a new code asked for
# between them, or its turn behind another prepare), plus room for the Gmail and Redis
# calls around it; added to the deadlines that cover opening the form.
MAIL_WAIT_S = ORACLE_BUDGET_S + 10


class VerifySource(Protocol):
    """The link (or code) Workday emails to confirm a new account, or with `reset` the link
    that sets a new password: (tenant, sent no earlier than). For a code, the job's `company`
    and the number of `digits` the page takes help tell it from other mail, and `resend` asks
    for a new one."""

    async def __call__(
        self,
        tenant: str,
        since: datetime,
        *,
        reset: bool = False,
        company: str = "",
        digits: int | None = None,
        resend: Resend | None = None,
    ) -> str | None: ...


class MailUnavailable(Exception):
    """Raised by a code or verify source when the inbox can't be read at all, as opposed to
    the email not having come: `why` is what the person is told, e.g. "Gmail access lapsed",
    and `reconnect` whether connecting Gmail again would fix it."""

    def __init__(self, why: str, *, reconnect: bool = True) -> None:
        super().__init__(why)
        self.why = why
        self.reconnect = reconnect


AdapterFor = Callable[[str], Adapter]


# How long a window's exit (trace save, redirect check) may run past apply_deadline.
_CLOSE_GRACE_S = 60.0


@dataclass(frozen=True, kw_only=True)
class _Run:
    """What a prepare or submit run hands down to the steps that do the work."""

    settings: Settings
    open_workspace: OpenWorkspace
    adapter_for: AdapterFor
    master: MasterResume | None = None
    llm: LLM | None = None
    code_source: CodeSource | None = None
    verify_source: VerifySource | None = None
    fill_essay_drafts: bool = False
    tick_terms_boxes: bool = False
    meanings: Meanings | None = None


class WrongChannel(Exception):
    def __init__(self, app: Application) -> None:
        super().__init__(f"application {app.id} goes through the {app.channel} channel")
        self.app = app


class InvalidAnswer(ValueError):
    pass


class NotRememberable(InvalidAnswer):
    """The edit is fine; only saving it for every job is refused, so he can untick and save."""


class AnswersLocked(Exception):
    pass


class Blocker(Schema):
    # An escalation.Reason, "page" for what the adapter saw, or "fill_mismatch".
    reason: str
    detail: str
    field_key: str | None = None


class AnswerEdit(Schema):
    field_key: str
    # None clears the answer.
    value: str | list[str] | None
    # Also save it to the profile's answer bank, for the next form that asks the same question.
    remember: bool = False
    # Also save it to his records: only for a school's start date they don't have yet.
    save_to_records: bool = False


class StartSave(Schema):
    """What became of a start date he asked to save to his records."""

    field_key: str
    saved: bool
    # The half of the start still to be typed before it can be saved.
    waiting_on: Literal["month", "year"] | None = None


class NothingPrepared(Exception):
    def __init__(self, app: Application) -> None:
        super().__init__(f"application {app.id} has no prepared form to hand over")
        self.app = app


class AlreadyClicked(Exception):
    def __init__(self, app: Application) -> None:
        super().__init__(already_clicked(app))
        self.app = app


def already_clicked(app: Application) -> str | None:
    """Why the form mustn't go out again: Teky clicked submit and never saw the result."""
    if app.applied_at is None:
        return None
    return (
        f"submit was already clicked at {app.applied_at.isoformat()}; check the company's "
        "portal before applying again by hand"
    )


class HandoffOutcome(StrEnum):
    SUBMITTED = "submitted"
    # The window closed without a confirmation page; the ATS's email can still settle it.
    CLOSED = "closed"
    TIMED_OUT = "timed_out"
    # The window couldn't be opened, so nothing was handed over.
    NO_WINDOW = "no_window"
    # The site redirected to a private address and the window was closed on it.
    STOPPED = "stopped"


class SubmitOutcome(StrEnum):
    SUBMITTED = "submitted"
    DRY_RUN = "dry_run"
    NEEDS_HUMAN = "needs_human"
    # Today's cap is used up; the application stays approved for tomorrow.
    CAPPED = "capped"
    # Not approved (any more), already submitted, not an ATS application, or a practice run.
    SKIPPED = "skipped"
