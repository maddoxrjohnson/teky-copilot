import asyncio
import uuid
from collections.abc import AsyncIterator, Collection, Mapping, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, ClassVar, cast

from playwright.async_api import Page
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from teky.apply.adapters.base import EmailCheck, FieldFill, FillReport, StepError, SubmitResult
from teky.apply.entries import Job, School
from teky.apply.form import FormField
from teky.apply.sheet import Answer, Documents, FileRef
from teky.config import Settings
from teky.db.models import Application, PreparedForm, ResumeVersion
from teky.domain.applications import ApplicationStatus
from teky.domain.enums import ApplicationChannel, ReviewKind, ReviewStatus
from teky.llm.base import LLM
from teky.preferences import DailyCaps, Preferences
from teky.resume.models import MasterResume
from teky.services import applying
from teky.services.applying import (
    CodeSource,
    SubmitOutcome,
    VerifySource,
    Workspace,
    get_prepared,
    submit_application,
)
from teky.services.workflow import resolve_review
from tests.factories import events_for, make_application, make_job, reviews_for

FORM_URL = "https://boards.greenhouse.io/acme/jobs/1"


def form() -> list[FormField]:
    return [
        FormField(key="#first_name", label="First Name", kind="text", required=True),
        FormField(key="#email", label="Email", kind="email", required=True),
        FormField(key="#resume", label="Resume/CV", kind="file", required=True),
        FormField(
            key="#authorized",
            label="Are you legally authorized to work in the United States?",
            kind="select",
            required=True,
            options=["Yes", "No"],
        ),
        FormField(
            key="#heard",
            label="How did you hear about us?",
            kind="select",
            options=["Referral", "Friend", "Other"],
        ),
    ]


def _shown(value: str | list[str] | FileRef) -> str | list[str]:
    return value.path.name if isinstance(value, FileRef) else value


@dataclass
class FakeAdapter:
    """Stands in for a board adapter: it remembers what it was asked to do and reports back
    whatever the test set up."""

    name: ClassVar[str] = "fake"
    steps: ClassVar[bool] = False

    pages: list[list[FormField]] = field(default_factory=lambda: [form()])
    blockers: list[str] = field(default_factory=list)
    # What the page puts up once the form has been filled in on a visit.
    blockers_after_fill: list[str] = field(default_factory=list)
    # Keys the page shows something else for after filling, per fill call.
    wrong: list[set[str]] = field(default_factory=list)
    result: SubmitResult = field(
        default_factory=lambda: SubmitResult(
            confirmed=True, confirmation_text="Thanks for applying!", url=FORM_URL + "/thanks"
        )
    )
    # What a resubmit with the emailed code returns, when the first submit asked for one.
    after_code_result: SubmitResult | None = None
    code_step: bool = False
    codes: list[str] = field(default_factory=list)
    # Set when the site wants the account's email address confirmed first.
    email_wanted: EmailCheck | None = None
    fail_open: Exception | None = None
    fail_fill: Exception | None = None
    fail_fields: Exception | None = None
    # What taking a pick off a covered menu shows, by field key; none where the site can't.
    menus: dict[str, FormField] = field(default_factory=dict)
    uncovered: list[str] = field(default_factory=list)
    resumes: list[tuple[list[Job], list[School]]] = field(default_factory=list)
    open_delay: float = 0.0
    opened: list[str] = field(default_factory=list)
    fills: list[list[Answer]] = field(default_factory=list)
    exact: list[bool] = field(default_factory=list)
    files: list[Documents] = field(default_factory=list)
    submits: int = 0
    filled_this_visit: bool = False

    def matches(self, url: str) -> bool:
        return True

    async def open(self, page: Page, url: str) -> None:
        await asyncio.sleep(self.open_delay)
        if self.fail_open is not None:
            raise self.fail_open
        self.opened.append(url)
        self.filled_this_visit = False

    async def fields(self, page: Page) -> list[FormField]:
        if self.fail_fields is not None:
            raise self.fail_fields
        # The last page set up is what every later visit sees.
        return self.pages.pop(0) if len(self.pages) > 1 else list(self.pages[0])

    async def new_fields(self, page: Page, known: Collection[str]) -> list[FormField]:
        return []

    async def fill(
        self,
        page: Page,
        answers: Sequence[Answer],
        files: Documents,
        *,
        fields: Sequence[FormField] | None = None,
        exact: bool = False,
    ) -> FillReport:
        if self.fail_fill is not None:
            raise self.fail_fill
        self.fills.append(list(answers))
        self.exact.append(exact)
        self.filled_this_visit = True
        self.files.append(files)
        wrong = self.wrong.pop(0) if self.wrong else set()
        kinds = {f.key: f.kind for f in fields or []}
        return FillReport(
            fields=[
                FieldFill(
                    field_key=a.field_key,
                    label=a.field_key,
                    kind=kinds.get(a.field_key),
                    expected=_shown(a.value),
                    actual="something else" if a.field_key in wrong else _shown(a.value),
                    ok=a.field_key not in wrong,
                )
                for a in answers
            ]
        )

    async def submit(self, page: Page, *, after_code: bool = False) -> SubmitResult:
        self.submits += 1
        if after_code and self.after_code_result is not None:
            return self.after_code_result
        return self.result

    async def code_requested(self, page: Page) -> bool:
        return self.code_step

    async def confirmed(self, page: Page) -> bool:
        return False

    async def enter_code(self, page: Page, code: str) -> None:
        self.codes.append(code)

    async def detect_blockers(self, page: Page) -> list[str]:
        after = self.blockers_after_fill if self.filled_this_visit else []
        return [*self.blockers, *after]

    async def next_step(self, page: Page) -> bool:
        return False

    def kept(self, field: FormField) -> bool:
        return False

    async def uncover(self, page: Page, field: FormField) -> FormField | None:
        self.uncovered.append(field.key)
        return self.menus.get(field.key)

    def use_resume(self, jobs: Sequence[Job], schools: Sequence[School]) -> None:
        self.resumes.append((list(jobs), list(schools)))

    async def add_entries(self, page: Page, wanted: Mapping[str, int]) -> list[str]:
        return []

    async def email_check(self, page: Page) -> EmailCheck | None:
        return self.email_wanted

    async def verify_email(self, page: Page, proof: str) -> None:
        raise AssertionError("the fake site sends no email")


def paged() -> list[list[FormField]]:
    first, email, resume, authorized, heard = form()
    return [[first, email], [resume], [authorized, heard]]


@dataclass
class PagedAdapter(FakeAdapter):
    """A form in pages, like Workday's: Next moves on from every page but the last, which is
    the one with the submit on it."""

    steps: ClassVar[bool] = True

    paged: list[list[FormField]] = field(default_factory=paged)
    # Questions a page adds once it has been filled in.
    reveals: dict[int, list[FormField]] = field(default_factory=dict)
    # Why Next won't leave a page.
    stuck: dict[int, str] = field(default_factory=dict)
    # What a page puts up when it's reached: a sign-in, a CAPTCHA.
    walls: dict[int, list[str]] = field(default_factory=dict)
    # Why a page can't be read.
    unreadable: dict[int, str] = field(default_factory=dict)
    # Entries a page's sections were left short of.
    short: dict[int, list[str]] = field(default_factory=dict)
    # Fields whose value the site read off the resume.
    keeps: set[str] = field(default_factory=set)
    at: int = 0
    filled: set[int] = field(default_factory=set)
    # The page each fill was made on, over every visit.
    filled_on: list[int] = field(default_factory=list)

    async def open(self, page: Page, url: str) -> None:
        await super().open(page, url)
        self.at = 0
        self.filled = set()

    async def fields(self, page: Page) -> list[FormField]:
        if self.at in self.unreadable:
            raise StepError(self.unreadable[self.at])
        revealed = self.reveals.get(self.at, []) if self.at in self.filled else []
        return [*self.paged[self.at], *revealed]

    async def new_fields(self, page: Page, known: Collection[str]) -> list[FormField]:
        return [f for f in await self.fields(page) if f.key not in known]

    async def fill(
        self,
        page: Page,
        answers: Sequence[Answer],
        files: Documents,
        *,
        fields: Sequence[FormField] | None = None,
        exact: bool = False,
    ) -> FillReport:
        here = {f.key for f in await self.fields(page)}
        report = await super().fill(
            page, [a for a in answers if a.field_key in here], files, fields=fields, exact=exact
        )
        self.filled.add(self.at)
        self.filled_on.append(self.at)
        elsewhere = [
            FieldFill(
                field_key=a.field_key,
                label=a.field_key,
                expected=_shown(a.value),
                error="the field isn't on the page",
            )
            for a in answers
            if a.field_key not in here
        ]
        return FillReport(fields=[*report.fields, *elsewhere])

    async def detect_blockers(self, page: Page) -> list[str]:
        return [*await super().detect_blockers(page), *self.walls.get(self.at, [])]

    async def next_step(self, page: Page) -> bool:
        if self.at in self.stuck:
            raise StepError(self.stuck[self.at])
        if self.at == len(self.paged) - 1:
            return False
        self.at += 1
        return True

    def kept(self, field: FormField) -> bool:
        return field.key in self.keeps

    async def add_entries(self, page: Page, wanted: Mapping[str, int]) -> list[str]:
        return self.short.get(self.at, [])


@dataclass
class FakeWorkspace:
    artifacts: Path
    shots: list[str] = field(default_factory=list)
    fail_screenshot: Exception | None = None

    @property
    def page(self) -> Page:
        return cast(Page, None)

    @asynccontextmanager
    async def untraced(self, *secrets: str) -> AsyncIterator[None]:
        yield

    async def retrace(self) -> None:
        pass

    async def screenshot(self, name: str) -> Path:
        if self.fail_screenshot is not None:
            raise self.fail_screenshot
        self.shots.append(name)
        path = self.artifacts / f"{len(self.shots):02d}-{name}.png"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"\x89PNG\r\n\x1a\nfake")
        return path


@dataclass
class StubPage:
    url: str = FORM_URL
    # What was run on the page, with what.
    ran: list[Any] = field(default_factory=list)

    def is_closed(self) -> bool:
        return False

    async def evaluate(self, script: str, arg: Any = None) -> None:
        self.ran.append(arg)


@dataclass
class StubWindow(FakeWorkspace):
    """A hand-off window whose page can be asked where it is."""

    stub: StubPage = field(default_factory=StubPage)

    @property
    def page(self) -> Page:
        return cast(Page, self.stub)


@dataclass
class FakeBrowser:
    artifacts: Path
    adapter: FakeAdapter = field(default_factory=FakeAdapter)
    workspaces: list[FakeWorkspace] = field(default_factory=list)
    # Raised as the session closes, the way application_session raises PrivateRedirect.
    fail_close: Exception | None = None
    fail_screenshot: Exception | None = None
    close_delay: float = 0.0
    # How long the window lingers after fail_close is raised, like the trace save that
    # follows a private redirect.
    hang_after_fail: float = 0.0
    # Set once fail_close is raised, so a test can cancel while the window hangs.
    failing: asyncio.Event = field(default_factory=asyncio.Event)

    @asynccontextmanager
    async def open(self, application_id: uuid.UUID) -> AsyncIterator[Workspace]:
        workspace = FakeWorkspace(
            self.artifacts / str(application_id), fail_screenshot=self.fail_screenshot
        )
        self.workspaces.append(workspace)
        yield workspace
        await asyncio.sleep(self.close_delay)
        if self.fail_close is not None:
            try:
                raise self.fail_close
            finally:
                self.failing.set()
                await asyncio.sleep(self.hang_after_fail)

    def adapter_for(self, url: str) -> FakeAdapter:
        return self.adapter


async def seed(
    db: AsyncSession,
    resume_pdf: Path,
    status: ApplicationStatus = ApplicationStatus.TAILORED,
    channel: ApplicationChannel = ApplicationChannel.ATS,
) -> Application:
    job = await make_job(db, "Backend Engineer", company="Acme")
    job.apply_url = FORM_URL
    job.description = "Build backend services."
    app = await make_application(db, job, status, channel=channel)
    version = await db.get_one(ResumeVersion, app.resume_version_id)
    version.pdf_path = str(resume_pdf)
    await db.flush()
    return app


ZONE = "America/New_York"


def prefs(cap: int = 10) -> Preferences:
    return Preferences(
        titles=["Engineer"], daily_caps=DailyCaps(applications_per_day=cap), timezone=ZONE
    )


@dataclass
class Harness:
    db: AsyncSession
    sessions: async_sessionmaker[AsyncSession]
    settings: Settings
    browser: FakeBrowser
    resume: Path
    master: MasterResume

    @property
    def adapter(self) -> FakeAdapter:
        return self.browser.adapter

    async def application(
        self, status: ApplicationStatus = ApplicationStatus.TAILORED
    ) -> Application:
        return await seed(self.db, self.resume, status)

    async def prepare(
        self,
        app: Application,
        *,
        verify_source: VerifySource | None = None,
        llm: LLM | None = None,
        **settings: Any,
    ) -> PreparedForm | None:
        form = await applying.prepare_application(
            self.sessions,
            app.id,
            settings=self.settings.model_copy(update=settings),
            master=self.master,
            llm=llm,
            open_workspace=self.browser.open,
            adapter_for=self.browser.adapter_for,
            verify_source=verify_source,
        )
        await self.db.refresh(app)
        return form

    async def approve(self, app: Application, kind: ReviewKind = ReviewKind.APPLICATION) -> None:
        [item] = await reviews_for(self.db, app.id, ReviewStatus.PENDING)
        assert item.kind is kind
        await resolve_review(self.db, item, ReviewStatus.APPROVED)

    async def ready(self) -> Application:
        app = await self.application()
        await self.prepare(app)
        assert app.status is ApplicationStatus.PENDING_REVIEW
        await self.approve(app)
        return app

    async def submit(
        self,
        app: Application,
        *,
        cap: int = 10,
        now: datetime | None = None,
        code_source: CodeSource | None = None,
        **settings: Any,
    ) -> SubmitOutcome:
        outcome = await submit_application(
            self.sessions,
            app.id,
            settings=self.settings.model_copy(update=settings),
            prefs=prefs(cap),
            open_workspace=self.browser.open,
            adapter_for=self.browser.adapter_for,
            now=now,
            code_source=code_source,
        )
        await self.db.refresh(app)
        return outcome

    async def form(self, app: Application) -> PreparedForm:
        form = await get_prepared(self.db, app.id)
        assert form is not None
        await self.db.refresh(form)
        return form

    async def event_kinds(self, app: Application) -> list[str]:
        return [e.kind for e in await events_for(self.db, app.id)]
