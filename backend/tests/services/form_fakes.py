import uuid
from collections.abc import AsyncIterator, Mapping, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import ClassVar, cast

from playwright.async_api import Page
from sqlalchemy.ext.asyncio import AsyncSession

from teky.apply.adapters.base import EmailCheck, FieldFill, FillReport, SubmitResult
from teky.apply.form import FormField
from teky.apply.sheet import Answer, Documents, FileRef
from teky.db.models import Application, ResumeVersion
from teky.domain.applications import ApplicationStatus
from teky.domain.enums import ApplicationChannel
from teky.services.applying import Workspace
from tests.factories import make_application, make_job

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
    grows: ClassVar[bool] = False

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
    fail_open: Exception | None = None
    opened: list[str] = field(default_factory=list)
    fills: list[list[Answer]] = field(default_factory=list)
    exact: list[bool] = field(default_factory=list)
    files: list[Documents] = field(default_factory=list)
    submits: int = 0
    filled_this_visit: bool = False

    def matches(self, url: str) -> bool:
        return True

    async def open(self, page: Page, url: str) -> None:
        if self.fail_open is not None:
            raise self.fail_open
        self.opened.append(url)
        self.filled_this_visit = False

    async def fields(self, page: Page) -> list[FormField]:
        # The last page set up is what every later visit sees.
        return self.pages.pop(0) if len(self.pages) > 1 else list(self.pages[0])

    async def fill(
        self,
        page: Page,
        answers: Sequence[Answer],
        files: Documents,
        *,
        fields: Sequence[FormField] | None = None,
        exact: bool = False,
    ) -> FillReport:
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

    async def add_entries(self, page: Page, wanted: Mapping[str, int]) -> list[str]:
        return []

    async def email_check(self, page: Page) -> EmailCheck | None:
        return None

    async def verify_email(self, page: Page, proof: str) -> None:
        raise AssertionError("the fake site sends no email")


@dataclass
class FakeWorkspace:
    artifacts: Path
    shots: list[str] = field(default_factory=list)

    @property
    def page(self) -> Page:
        return cast(Page, None)

    @asynccontextmanager
    async def untraced(self, *secrets: str) -> AsyncIterator[None]:
        yield

    async def screenshot(self, name: str) -> Path:
        self.shots.append(name)
        path = self.artifacts / f"{len(self.shots):02d}-{name}.png"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"\x89PNG\r\n\x1a\nfake")
        return path


@dataclass
class FakeBrowser:
    artifacts: Path
    adapter: FakeAdapter = field(default_factory=FakeAdapter)
    workspaces: list[FakeWorkspace] = field(default_factory=list)

    @asynccontextmanager
    async def open(self, application_id: uuid.UUID) -> AsyncIterator[Workspace]:
        workspace = FakeWorkspace(self.artifacts / str(application_id))
        self.workspaces.append(workspace)
        yield workspace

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
