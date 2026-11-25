import asyncio
import uuid
from collections.abc import AsyncIterator, Callable
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

import pytest
from playwright.async_api import Browser, Page, Route
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from teky.apply.adapters import Adapter, GreenhouseAdapter
from teky.apply.adapters import adapter_for as real_adapter_for
from teky.apply.adapters.base import FillError, FillReport
from teky.apply.browser import application_session
from teky.config import Settings
from teky.db.models import Application, Company, Job
from teky.domain.applications import ApplicationStatus
from teky.domain.enums import AtsProvider, ReviewStatus
from teky.preferences import Preferences
from teky.resume.models import MasterResume
from teky.services import applying
from teky.services.applying import AnswerEdit, SubmitOutcome, Workspace, edit_answers, get_prepared
from teky.services.workflow import resolve_review
from tests.apply.mock_ats import LOCAL, MockATS
from tests.factories import events_for, reviews_for
from tests.fakes import no_pause
from tests.resume.canned import FIXTURES
from tests.services.form_fakes import seed

pytestmark = [pytest.mark.browser, pytest.mark.db]


async def test_prepare_review_and_submit_on_a_real_page(
    db: AsyncSession,
    *,
    settings: Settings,
    browser: Browser,
    ats: MockATS,
    master: MasterResume,
    tmp_path: Path,
) -> None:
    sessions = async_sessionmaker(
        bind=db.bind, expire_on_commit=False, join_transaction_mode="create_savepoint"
    )
    tuned = settings.model_copy(
        update={
            "artifacts_dir": tmp_path / "artifacts",
            "profile_path": FIXTURES / "profile.yaml",
            "apply_dry_run": False,
        }
    )
    resume = tmp_path / "Jordan_Rivera_Resume.pdf"
    resume.write_bytes(b"%PDF-1.4 tailored resume")
    app = await seed(db, resume)
    job = await db.get_one(Job, app.job_id)
    job.apply_url = ats.url("greenhouse")
    await db.flush()

    @asynccontextmanager
    async def workspace(app_id: uuid.UUID) -> AsyncIterator[Workspace]:
        async with application_session(
            browser, tuned.artifacts_dir, app_id, trace=False, allowed_hosts=LOCAL
        ) as s:
            yield s

    def adapter_for(url: str) -> GreenhouseAdapter:
        return GreenhouseAdapter(pace=no_pause)

    await applying.prepare_application(
        sessions,
        app.id,
        settings=tuned,
        master=master,
        llm=None,
        open_workspace=workspace,
        adapter_for=adapter_for,
    )
    await db.refresh(app)
    # Without an LLM the open questions are left for the person, the rest is filled.
    assert app.status is ApplicationStatus.NEEDS_HUMAN
    form = await get_prepared(db, app.id)
    assert form is not None
    fields = {f.label: f for f in applying.form_fields(form)}
    assert set(applying.missing_required(list(fields.values()), applying.form_sheet(form))) == {
        fields["How many years of professional experience do you have with Kubernetes?"].key,
        fields["Why do you want to work at Acme Robotics?"].key,
        fields["Which offices could you work from?"].key,
    }
    offices = fields["Which offices could you work from?"]

    await edit_answers(
        db,
        app,
        [
            AnswerEdit(field_key=fields[label].key, value=value)
            for label, value in [
                ("How many years of professional experience do you have with Kubernetes?", "2"),
                ("Why do you want to work at Acme Robotics?", "I like robots that ship."),
                ("Which offices could you work from?", [offices.options[0]]),
            ]
        ],
    )
    [item] = await reviews_for(db, app.id, ReviewStatus.PENDING)
    await resolve_review(db, item, ReviewStatus.APPROVED)

    outcome = await applying.submit_application(
        sessions,
        app.id,
        settings=tuned,
        prefs=Preferences(titles=["Engineer"]),
        open_workspace=workspace,
        adapter_for=adapter_for,
    )

    submitted = await db.get_one(Application, app.id)
    await db.refresh(submitted)
    assert outcome is SubmitOutcome.SUBMITTED, submitted.failure_reason
    assert submitted.status is ApplicationStatus.SUBMITTED
    posted = ats.last("greenhouse")
    assert posted.value("first_name") == "Jordan"
    assert posted.files["resume"].filename == "Jordan Rivera Resume.pdf"
    assert posted.value("question_32541507") == "I like robots that ship."
    assert posted.value("question_32541506") == "2"
    assert posted.fields["question_32541508[]"] == ["1101"]
    await db.refresh(form)
    assert form.confirmation_text
    assert form.final_screenshot_path is not None


COMPANY_PAGE = "https://careers.acme-robotics.example/jobs/1"
GREENHOUSE_EMBED = "https://job-boards.greenhouse.io/embed/job_app?for=acme&token=1"


@pytest.mark.parametrize("dry_run", [False, True])
async def test_a_form_embedded_in_a_careers_page_is_prepared_and_submitted_in_its_frame(
    db: AsyncSession,
    *,
    dry_run: bool,
    settings: Settings,
    browser: Browser,
    ats: MockATS,
    master: MasterResume,
    tmp_path: Path,
) -> None:
    sessions = async_sessionmaker(
        bind=db.bind, expire_on_commit=False, join_transaction_mode="create_savepoint"
    )
    tuned = settings.model_copy(
        update={
            "artifacts_dir": tmp_path / "artifacts",
            "profile_path": FIXTURES / "profile.yaml",
            "apply_dry_run": dry_run,
        }
    )
    resume = tmp_path / "Jordan_Rivera_Resume.pdf"
    resume.write_bytes(b"%PDF-1.4 tailored resume")
    app = await seed(db, resume)
    job = await db.get_one(Job, app.job_id)
    job.apply_url = COMPANY_PAGE
    await db.flush()

    async def abort(route: Route) -> None:
        await route.abort()

    async def company(route: Route) -> None:
        await route.fulfill(
            content_type="text/html",
            body=f'<h1>Careers</h1><div id="grnhse_app"><iframe id="grnhse_iframe" '
            f'src="{GREENHOUSE_EMBED}"></iframe></div>',
        )

    async def greenhouse(route: Route) -> None:
        # The mock stands in for Greenhouse: the form, its script, and the POST with its redirect.
        path = urlsplit(route.request.url).path
        mock = ats.url("greenhouse" if path == "/embed/job_app" else path)
        await route.fulfill(response=await route.fetch(url=mock))

    @asynccontextmanager
    async def workspace(app_id: uuid.UUID) -> AsyncIterator[Workspace]:
        async with application_session(
            browser, tuned.artifacts_dir, app_id, trace=False, allowed_hosts=LOCAL
        ) as s:
            await s.page.route("**/*", abort)
            await s.page.route("https://careers.acme-robotics.example/**", company)
            await s.page.route("https://job-boards.greenhouse.io/**", greenhouse)
            yield s

    def adapters(url: str) -> Adapter:
        return real_adapter_for(url, pace=no_pause)

    await applying.prepare_application(
        sessions,
        app.id,
        settings=tuned,
        master=master,
        llm=None,
        open_workspace=workspace,
        adapter_for=adapters,
    )
    form = await get_prepared(db, app.id)
    assert form is not None
    fields = {f.label: f for f in applying.form_fields(form)}
    assert "First Name" in fields
    await edit_answers(
        db,
        app,
        [
            AnswerEdit(field_key=fields[label].key, value=value)
            for label, value in [
                ("How many years of professional experience do you have with Kubernetes?", "2"),
                ("Why do you want to work at Acme Robotics?", "I like robots that ship."),
                (
                    "Which offices could you work from?",
                    [fields["Which offices could you work from?"].options[0]],
                ),
            ]
        ],
    )
    [item] = await reviews_for(db, app.id, ReviewStatus.PENDING)
    await resolve_review(db, item, ReviewStatus.APPROVED)

    outcome = await applying.submit_application(
        sessions,
        app.id,
        settings=tuned,
        prefs=Preferences(titles=["Engineer"]),
        open_workspace=workspace,
        adapter_for=adapters,
    )

    after = await db.get_one(Application, app.id)
    await db.refresh(after)
    if dry_run:
        assert outcome is SubmitOutcome.DRY_RUN, after.failure_reason
        assert ats.submissions == []
        return
    assert outcome is SubmitOutcome.SUBMITTED, after.failure_reason
    posted = ats.last("greenhouse")
    assert posted.value("first_name") == "Jordan"
    assert posted.files["resume"].filename == "Jordan Rivera Resume.pdf"
    assert posted.value("question_32541507") == "I like robots that ship."
    await db.refresh(form)
    assert form.confirmation_text


@dataclass
class _Refused:
    """A Greenhouse job whose careers page refuses the browser outright."""

    sessions: async_sessionmaker[AsyncSession]
    settings: Settings
    app: Application
    workspace: Callable[[uuid.UUID], AbstractAsyncContextManager[Workspace]]
    company_requests: list[str]
    greenhouse_requests: list[str]

    @staticmethod
    def adapters(url: str) -> Adapter:
        return real_adapter_for(url, pace=no_pause)

    async def prepare(self, master: MasterResume) -> None:
        await applying.prepare_application(
            self.sessions,
            self.app.id,
            settings=self.settings,
            master=master,
            llm=None,
            open_workspace=self.workspace,
            adapter_for=self.adapters,
        )


async def _refused_careers_page(
    db: AsyncSession,
    *,
    settings: Settings,
    browser: Browser,
    ats: MockATS,
    tmp_path: Path,
    slug: str | None = "acme",
    gh_jid: str = "1",
    greenhouse_refuses: bool = False,
) -> _Refused:
    sessions = async_sessionmaker(
        bind=db.bind, expire_on_commit=False, join_transaction_mode="create_savepoint"
    )
    tuned = settings.model_copy(
        update={
            "artifacts_dir": tmp_path / "artifacts",
            "profile_path": FIXTURES / "profile.yaml",
            "apply_dry_run": True,
        }
    )
    resume = tmp_path / "Jordan_Rivera_Resume.pdf"
    resume.write_bytes(b"%PDF-1.4 tailored resume")
    app = await seed(db, resume)
    job = await db.get_one(Job, app.job_id)
    job.apply_url = f"{COMPANY_PAGE}?gh_jid={gh_jid}"
    job.ats_provider = AtsProvider.GREENHOUSE
    job.ats_job_id = "1"
    company = await db.get_one(Company, job.company_id)
    company.ats_provider = AtsProvider.GREENHOUSE
    company.ats_slug = slug
    await db.flush()
    company_requests: list[str] = []
    greenhouse_requests: list[str] = []

    async def abort(route: Route) -> None:
        await route.abort()

    async def refuse_company(route: Route) -> None:
        company_requests.append(route.request.url)
        await route.abort("connectionrefused")

    async def greenhouse(route: Route) -> None:
        greenhouse_requests.append(route.request.url)
        if greenhouse_refuses:
            await route.abort("connectionrefused")
            return
        path = urlsplit(route.request.url).path
        mock = ats.url("greenhouse" if path == "/embed/job_app" else path)
        await route.fulfill(response=await route.fetch(url=mock))

    @asynccontextmanager
    async def workspace(app_id: uuid.UUID) -> AsyncIterator[Workspace]:
        async with application_session(
            browser, tuned.artifacts_dir, app_id, trace=False, allowed_hosts=LOCAL
        ) as s:
            await s.page.route("**/*", abort)
            await s.page.route("https://careers.acme-robotics.example/**", refuse_company)
            await s.page.route("https://job-boards.greenhouse.io/**", greenhouse)
            yield s

    return _Refused(sessions, tuned, app, workspace, company_requests, greenhouse_requests)


async def test_a_careers_page_that_refuses_the_browser_is_filled_on_greenhouses_own_form(
    db: AsyncSession,
    *,
    settings: Settings,
    browser: Browser,
    ats: MockATS,
    master: MasterResume,
    tmp_path: Path,
) -> None:
    run = await _refused_careers_page(
        db, settings=settings, browser=browser, ats=ats, tmp_path=tmp_path
    )

    await run.prepare(master)

    form = await get_prepared(db, run.app.id)
    assert form is not None
    fields = {f.label: f for f in applying.form_fields(form)}
    assert "First Name" in fields
    assert form.adapter == "greenhouse"
    assert any(
        parse_qs(urlsplit(url).query) == {"for": ["acme"], "token": ["1"]}
        and urlsplit(url).path == "/embed/job_app"
        for url in run.greenhouse_requests
    )
    await edit_answers(
        db,
        run.app,
        [
            AnswerEdit(field_key=fields[label].key, value=value)
            for label, value in [
                ("How many years of professional experience do you have with Kubernetes?", "2"),
                ("Why do you want to work at Acme Robotics?", "I like robots that ship."),
                (
                    "Which offices could you work from?",
                    [fields["Which offices could you work from?"].options[0]],
                ),
            ]
        ],
    )
    [item] = await reviews_for(db, run.app.id, ReviewStatus.PENDING)
    await resolve_review(db, item, ReviewStatus.APPROVED)

    outcome = await applying.submit_application(
        run.sessions,
        run.app.id,
        settings=run.settings,
        prefs=Preferences(titles=["Engineer"]),
        open_workspace=run.workspace,
        adapter_for=run.adapters,
    )

    after = await db.get_one(Application, run.app.id)
    await db.refresh(after)
    assert outcome is SubmitOutcome.DRY_RUN, after.failure_reason
    assert ats.submissions == []
    # One load of the company page per run, never retried.
    assert len(run.company_requests) == 2


async def test_a_refused_careers_page_whose_greenhouse_form_also_fails_waits_with_a_plain_reason(
    db: AsyncSession,
    *,
    settings: Settings,
    browser: Browser,
    ats: MockATS,
    master: MasterResume,
    tmp_path: Path,
) -> None:
    run = await _refused_careers_page(
        db, settings=settings, browser=browser, ats=ats, tmp_path=tmp_path, greenhouse_refuses=True
    )

    await run.prepare(master)

    after = await db.get_one(Application, run.app.id)
    await db.refresh(after)
    assert after.status is ApplicationStatus.NEEDS_HUMAN
    assert after.failure_reason is not None
    assert "the site refused the automated browser; apply in your own browser" in (
        after.failure_reason
    )
    assert "Page.goto" not in after.failure_reason
    assert len(run.company_requests) == 1
    assert len(run.greenhouse_requests) == 1


@pytest.mark.parametrize(("slug", "gh_jid"), [(None, "1"), ("acme", "2")])
async def test_a_refused_careers_page_not_known_to_be_on_greenhouse_is_left_as_today(
    db: AsyncSession,
    *,
    slug: str | None,
    gh_jid: str,
    settings: Settings,
    browser: Browser,
    ats: MockATS,
    master: MasterResume,
    tmp_path: Path,
) -> None:
    run = await _refused_careers_page(
        db, settings=settings, browser=browser, ats=ats, tmp_path=tmp_path, slug=slug, gh_jid=gh_jid
    )

    await run.prepare(master)

    after = await db.get_one(Application, run.app.id)
    await db.refresh(after)
    assert after.status is ApplicationStatus.NEEDS_HUMAN
    assert after.failure_reason is not None
    assert "net::ERR_CONNECTION_REFUSED" in after.failure_reason
    assert run.greenhouse_requests == []
    assert len(run.company_requests) == 1


async def test_a_handed_off_form_is_filled_and_left_for_the_user_to_submit(
    db: AsyncSession,
    *,
    settings: Settings,
    browser: Browser,
    ats: MockATS,
    master: MasterResume,
    tmp_path: Path,
) -> None:
    sessions = async_sessionmaker(
        bind=db.bind, expire_on_commit=False, join_transaction_mode="create_savepoint"
    )
    tuned = settings.model_copy(
        update={"artifacts_dir": tmp_path / "artifacts", "profile_path": FIXTURES / "profile.yaml"}
    )
    resume = tmp_path / "resume.pdf"
    resume.write_bytes(b"%PDF-1.4 tailored resume")
    app = await seed(db, resume)
    job = await db.get_one(Job, app.job_id)
    job.apply_url = ats.url("greenhouse")
    await db.flush()
    pages: list[Page] = []

    @asynccontextmanager
    async def workspace(app_id: uuid.UUID) -> AsyncIterator[Workspace]:
        async with application_session(
            browser, tuned.artifacts_dir, app_id, trace=False, allowed_hosts=LOCAL
        ) as s:
            pages.append(s.page)
            yield s

    filled = asyncio.Event()

    class Watched(GreenhouseAdapter):
        async def fill(self, *args: Any, **kwargs: Any) -> FillReport:
            report = await super().fill(*args, **kwargs)
            filled.set()
            return report

    def adapter_for(url: str) -> GreenhouseAdapter:
        return Watched(pace=no_pause)

    await applying.prepare_application(
        sessions,
        app.id,
        settings=tuned,
        master=master,
        llm=None,
        open_workspace=workspace,
        adapter_for=adapter_for,
    )
    await db.refresh(app)
    assert app.status is ApplicationStatus.NEEDS_HUMAN
    submits = len(ats.submissions)

    revealed: list[str] = []

    async def reveal(page: Page) -> None:
        # The window is only shown once it's filled in.
        revealed.append(await page.input_value("#first_name"))

    handoff = asyncio.create_task(
        applying.hand_off(
            sessions,
            app.id,
            settings=tuned,
            open_window=workspace,
            adapter_for=adapter_for,
            watch_s=30,
            poll_s=0.1,
            linger_s=0,
            reveal=reveal,
        )
    )
    # The user, once the form is filled in: Teky itself never clicks submit.
    filled.clear()
    await asyncio.wait_for(filled.wait(), 60)
    assert len(ats.submissions) == submits
    await pages[1].click("text=Submit application")

    assert await handoff is applying.HandoffOutcome.SUBMITTED
    assert revealed == ["Jordan"]
    await db.refresh(app)
    assert app.status is ApplicationStatus.SUBMITTED
    assert app.handed_off_at is not None
    assert ats.last("greenhouse").value("first_name") == "Jordan"
    kinds = [e.kind for e in await events_for(db, app.id)]
    assert "handed_off" in kinds
    assert "submitted_in_window" in kinds


async def test_a_hand_off_says_what_it_couldnt_fill(
    db: AsyncSession,
    *,
    settings: Settings,
    browser: Browser,
    ats: MockATS,
    master: MasterResume,
    tmp_path: Path,
) -> None:
    sessions = async_sessionmaker(
        bind=db.bind, expire_on_commit=False, join_transaction_mode="create_savepoint"
    )
    tuned = settings.model_copy(
        update={"artifacts_dir": tmp_path / "artifacts", "profile_path": FIXTURES / "profile.yaml"}
    )
    resume = tmp_path / "resume.pdf"
    resume.write_bytes(b"%PDF-1.4 tailored resume")
    app = await seed(db, resume)
    job = await db.get_one(Job, app.job_id)
    job.apply_url = ats.url("greenhouse")
    await db.flush()

    @asynccontextmanager
    async def workspace(app_id: uuid.UUID) -> AsyncIterator[Workspace]:
        async with application_session(
            browser, tuned.artifacts_dir, app_id, trace=False, allowed_hosts=LOCAL
        ) as s:
            yield s

    handing_off = False

    class Lossy(GreenhouseAdapter):
        async def _fill_one(self, page: Page, field: Any, *args: Any, **kwargs: Any) -> Any:
            # A choice the page didn't take, the way Eightfold's dropdowns sometimes don't.
            if handing_off and field.key == "#last_name":
                raise FillError("the page didn't take it")
            return await super()._fill_one(page, field, *args, **kwargs)

    def adapter_for(url: str) -> GreenhouseAdapter:
        return Lossy(pace=no_pause)

    await applying.prepare_application(
        sessions,
        app.id,
        settings=tuned,
        master=master,
        llm=None,
        open_workspace=workspace,
        adapter_for=adapter_for,
    )
    await db.refresh(app)
    assert app.status is ApplicationStatus.NEEDS_HUMAN

    shown: list[dict[str, Any]] = []

    async def reveal(page: Page) -> None:
        shown.append(
            await page.evaluate(
                """() => ({
                    notice: document.querySelector("#teky-unfilled")?.innerText ?? "",
                    outlined: getComputedStyle(document.querySelector("#last_name")).outlineStyle,
                    others: getComputedStyle(document.querySelector("#first_name")).outlineStyle,
                })"""
            )
        )

    handing_off = True
    outcome = await applying.hand_off(
        sessions,
        app.id,
        settings=tuned,
        open_window=workspace,
        adapter_for=adapter_for,
        watch_s=0,
        reveal=reveal,
    )

    assert outcome is applying.HandoffOutcome.TIMED_OUT
    [window] = shown
    assert "Last Name" in window["notice"]
    assert "First Name" not in window["notice"]
    assert (window["outlined"], window["others"]) == ("solid", "none")
    events = await events_for(db, app.id)
    [unfilled] = [e for e in events if e.kind == "handoff_unfilled"]
    assert unfilled.payload == {"fields": ["Last Name: couldn't be filled in"]}
