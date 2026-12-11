import asyncio
import json
import re
import uuid
import zipfile
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
import structlog
from playwright.async_api import Browser, Page
from playwright.async_api import Error as PlaywrightError
from pydantic import SecretStr
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from teky.apply.adapters import workday as workday_module
from teky.apply.adapters.base import SERVER_ERROR, Pace
from teky.apply.adapters.workday import WORKDAY_BUSY, WorkdayAdapter
from teky.apply.adapters.workday_account import (
    ALREADY_APPLIED,
    SIGN_IN_FAILED,
    VERIFY_EMAIL,
    VERIFY_EMAIL_SENT_HELP,
    resend_recent,
    resend_waiting,
    reset_failed,
    reset_recent,
    reset_stopped,
    reset_waiting,
)
from teky.apply.adapters.workday_sign_in import ALREADY_THERE, WorkdaySignIn
from teky.apply.answers import NEEDS_HUMAN, DraftAnswer, DraftAnswers
from teky.apply.browser import application_session, artifacts_for
from teky.apply.form import FormField
from teky.config import Settings
from teky.db.models import Application, AtsAccount, Job, Notification
from teky.domain.applications import ApplicationStatus
from teky.domain.enums import NotificationKind, ReviewStatus
from teky.ingest.tokens import TokenCipher
from teky.llm.fake import FakeLLM, LLMCall
from teky.preferences import Preferences
from teky.resume.models import MasterResume
from teky.services import applying
from teky.services.applying import AnswerEdit, SubmitOutcome, Workspace, edit_answers, get_prepared
from teky.services.ats_accounts import AccountStore, get_or_create, mark_fixed, mark_used
from teky.services.security_codes import SLACK
from teky.services.workflow import resolve_review
from tests.apply.mock_ats import LOCAL, LOCKED_OUT, MockATS
from tests.factories import reviews_for
from tests.fakes import no_pause
from tests.resume.canned import FIXTURES
from tests.services.form_fakes import seed

pytestmark = [pytest.mark.browser, pytest.mark.db]

POSTING = "workday/acme/job/Columbus-OH/Software-Engineer_R123"
EMAIL = "jordan.rivera@example.com"
# The mock tenant's host, which is what accounts are kept under.
SITE = "127.0.0.1"
# What the stand-in model says to the questions the profile and answer bank leave open.
DRAFTS = {
    "Phone Device Type": "Mobile",
    "Have you previously worked for Acme Robotics?": "No",
    "From": "05/2024",
}
_ACTIVE_STEP = "[data-automation-id=progressBarActiveStep]"
_FORM = re.compile(r'source="application form">\n(.*)\n</untrusted>', re.DOTALL)


def drafts(call: LLMCall) -> DraftAnswers:
    content = call.messages[0]["content"]
    assert isinstance(content, str)
    match = _FORM.search(content)
    assert match is not None
    return DraftAnswers(
        answers=[
            DraftAnswer(
                field_key=q["key"],
                value=DRAFTS.get(q["label"], NEEDS_HUMAN),
                confidence=0.9,
                rationale="from the test",
            )
            for q in json.loads(match[1])
        ]
    )


@dataclass
class Tenant:
    """One application to the mock Workday tenant, and everything Teky needs to work on it."""

    db: AsyncSession
    ats: MockATS
    browser: Browser
    settings: Settings
    master: MasterResume
    app: Application
    sessions: async_sessionmaker[AsyncSession]
    store: AccountStore
    checked: list[tuple[str, datetime]] = field(default_factory=list)
    pages: list[Page] = field(default_factory=list)
    # What every box on the page held when its window closed.
    typed: list[list[str]] = field(default_factory=list)
    social_clicks: list[bool] = field(default_factory=list)
    # The wizard page each window was on when it closed.
    last_steps: list[str] = field(default_factory=list)
    page_timeout_ms: float = 10_000
    settle_ms: float | None = None
    submit_timeout_s: float = 20
    trace: bool = False

    @asynccontextmanager
    async def workspace(self, app_id: uuid.UUID) -> AsyncIterator[Workspace]:
        async with application_session(
            self.browser,
            self.settings.artifacts_dir,
            app_id,
            trace=self.trace,
            kind="prepare",
            allowed_hosts=LOCAL,
        ) as s:
            s.page.set_default_timeout(10_000)
            self.pages.append(s.page)
            yield s
            self.typed.append(
                await s.page.evaluate(
                    "() => [...document.querySelectorAll('input')]"
                    ".filter((i) => !['checkbox', 'radio'].includes(i.type))"
                    ".map((i) => i.value).filter(Boolean)"
                )
            )
            self.social_clicks.append(await s.page.evaluate("() => !!window.socialClicked"))
            step = s.page.locator(_ACTIVE_STEP)
            self.last_steps.append(await step.inner_text() if await step.count() else "")

    adapter_class: type[WorkdayAdapter] = WorkdayAdapter
    pace: Pace = no_pause

    def adapter_for(self, url: str) -> WorkdayAdapter:
        extra = {} if self.settle_ms is None else {"settle_ms": self.settle_ms}
        return self.adapter_class(
            pace=self.pace,
            accounts=self.store,
            page_timeout_ms=self.page_timeout_ms,
            submit_timeout_s=self.submit_timeout_s,
            **extra,
        )

    async def inbox(
        self, tenant: str, since: datetime, *, reset: bool = False, **_: object
    ) -> str | None:
        # The applicant's mailbox: the newest link of the kind asked for that the tenant sent,
        # read back as far as the real inbox does, a little before `since`.
        self.checked.append((tenant, since))
        workday = self.ats.workday
        for (_, path), sent in reversed(list(zip(workday.mail, workday.mail_sent, strict=True))):
            if sent < since - SLACK:
                return None
            if ("/passwordreset/" in path) == reset:
                return self.ats.url(path)
        return None

    async def prepare(self) -> None:
        llm = FakeLLM()
        llm.add(DraftAnswers, *[drafts] * 10)
        await applying.prepare_application(
            self.sessions,
            self.app.id,
            settings=self.settings,
            master=self.master,
            llm=llm,
            open_workspace=self.workspace,
            adapter_for=self.adapter_for,
            verify_source=self.inbox,
        )
        await self.db.refresh(self.app)

    async def approve(self) -> None:
        [item] = await reviews_for(self.db, self.app.id, ReviewStatus.PENDING)
        await resolve_review(self.db, item, ReviewStatus.APPROVED)

    async def submit(self) -> SubmitOutcome:
        outcome = await applying.submit_application(
            self.sessions,
            self.app.id,
            settings=self.settings,
            prefs=Preferences(titles=["Engineer"]),
            open_workspace=self.workspace,
            adapter_for=self.adapter_for,
            verify_source=self.inbox,
        )
        await self.db.refresh(self.app)
        return outcome

    async def form(self) -> tuple[dict[str, applying.FormField], applying.AnswerSheet]:
        form = await get_prepared(self.db, self.app.id)
        assert form is not None
        await self.db.refresh(form)
        return {f.label: f for f in applying.form_fields(form)}, applying.form_sheet(form)


@pytest.fixture
async def tenant(
    db: AsyncSession,
    *,
    settings: Settings,
    browser: Browser,
    ats: MockATS,
    master: MasterResume,
    tmp_path: Path,
) -> Tenant:
    sessions = async_sessionmaker(
        bind=db.bind, expire_on_commit=False, join_transaction_mode="create_savepoint"
    )
    tuned = settings.model_copy(
        update={
            "artifacts_dir": tmp_path / "artifacts",
            "profile_path": FIXTURES / "profile.yaml",
            "secret_key": SecretStr("a test key that is long enough"),
        }
    )
    resume = tmp_path / "resume.pdf"
    resume.write_bytes(b"%PDF-1.4 tailored resume")
    app = await seed(db, resume)
    job = await db.get_one(Job, app.job_id)
    job.apply_url = ats.url(POSTING)
    await db.flush()
    store = AccountStore(sessions, TokenCipher(tuned), EMAIL)
    return Tenant(db, ats, browser, tuned, master, app, sessions, store)


async def test_prepare_makes_an_account_confirms_it_and_fills_every_page(tenant: Tenant) -> None:
    await tenant.prepare()

    assert tenant.app.status is ApplicationStatus.PENDING_REVIEW, tenant.app.failure_reason
    workday = tenant.ats.workday
    assert workday.created == [EMAIL]
    # Only the account's own terms were agreed to, not the job alerts beside them.
    assert workday.accounts[EMAIL]["job_alerts"] is False
    # Signed in once the emailed link was opened, and never with Google or LinkedIn.
    assert workday.sign_ins == [EMAIL]
    assert tenant.social_clicks == [False]
    [(checked_tenant, _)] = tenant.checked
    assert checked_tenant == "127.0.0.1"
    [account] = (await tenant.db.scalars(select(AtsAccount))).all()
    assert account.email == EMAIL
    assert account.verified_at is not None
    assert account.last_used_at is not None
    password = TokenCipher(tenant.settings).decrypt(account.encrypted_password)
    assert workday.accounts[EMAIL]["password"] == password
    assert password.encode() not in account.encrypted_password

    fields, sheet = await tenant.form()
    # Every page's questions, each under its page's title.
    assert {f.key.split(" :: ")[0] for f in fields.values()} == {
        "My Information",
        "My Experience",
        "Application Questions",
        "Voluntary Disclosures",
    }
    assert fields["Resume/CV"].kind == "file"
    assert fields["Desired Start Date"].kind == "date"
    # Read once the slow list has its countries, not just its "Select One".
    assert fields["Country"].options == ["Select One", "Canada", "United States of America"]
    # The honeypot is never a question.
    assert not [label for label in fields if "robots" in label]
    answers = {a.field_key: a for a in sheet.answers}
    assert answers[fields["State"].key].value == "Ohio"
    assert answers[fields["Desired Start Date"].key].value == "2026-06-01"
    # My Experience's sections, empty to begin with: an entry for each job and school on the
    # resume, and its skills where Workday's list has them.
    sent = workday.drafts[EMAIL]
    assert sent["entries"] == {"work": 3, "education": 1}
    assert (sent["work1_jobTitle"], sent["work1_company"]) == (
        "Software Engineering Intern, Platform",
        "Cobalt Labs",
    )
    assert (sent["work1_from"], sent["work1_to"]) == ("5/2025", "8/2025")
    # Each job's own place, never the candidate's home address, though CVS numbers its entries
    # 6, 15 and 24 and heads them with no number.
    assert (sent["work1_location"], sent["work2_location"]) == ("Chicago, IL", "Cleveland, OH")
    assert sent["work1_description"].startswith("• Built a rate-limiting service")
    assert sent["work3_company"] == "Northfield State University, Systems Lab"
    # The school found by searching for it, and the field of study past the rows first drawn.
    assert sent["education1_school"] == ["Northfield State University"]
    assert sent["education1_degree"] == "Bachelor's Degree"
    assert (sent["education1_field"], sent["education1_gpa"]) == ("Computer Science", "3.78")
    assert "Python" in sent["skills"]
    assert "Go" in sent["skills"]
    assert "Google Ads" not in sent["skills"]
    form = await get_prepared(tenant.db, tenant.app.id)
    assert form is not None
    assert all(f["ok"] for f in form.fill_report), [f for f in form.fill_report if not f["ok"]]
    # Filled up to Review, and nothing sent.
    assert workday.submitted == []
    assert tenant.pages[0].url.endswith("/apply/applyManually")
    # The site's own Settings menu, outside the application, was never opened to read it.
    assert workday.settings_clicks == 0


async def test_a_box_redrawn_under_a_new_id_is_skipped_not_waited_for(
    tenant: Tenant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """CVS redrew its phone section while Teky opened other dropdowns, and the SMS box it had
    just read vanished under its old id."""
    read = workday_module.extract_fields

    async def with_a_vanished_box(page: Page, **kw: Any) -> list[FormField]:
        found = await read(page, **kw)
        gone = FormField(key="#antfm", label="SMS Opt-in", kind="checkbox", options=["SMS Opt-in"])
        return [*found, gone]

    monkeypatch.setattr(workday_module, "extract_fields", with_a_vanished_box)
    started = asyncio.get_running_loop().time()
    await tenant.prepare()

    assert tenant.app.status is ApplicationStatus.PENDING_REVIEW, tenant.app.failure_reason
    fields, _ = await tenant.form()
    assert not [k for k in fields if k.endswith("#antfm")]
    # Each look at the vanished box gives up within seconds, not the 15 it once waited.
    assert asyncio.get_running_loop().time() - started < 60


def answering_source(tenant: Tenant, tmp_path: Path, answer: str) -> None:
    profile = (FIXTURES / "profile.yaml").read_text()
    assert "answer: Company careers page" in profile
    path = tmp_path / "profile.yaml"
    path.write_text(profile.replace("answer: Company careers page", f"answer: {answer}"))
    tenant.settings = tenant.settings.model_copy(update={"profile_path": path})


async def test_a_menu_answer_goes_down_its_nested_list(tenant: Tenant, tmp_path: Path) -> None:
    """CVS's "How Did You Hear About Us?": Job Boards opens a list of the boards themselves,
    drawn a few rows at a time, so LinkedIn is only there once the list is scrolled."""
    answering_source(tenant, tmp_path, "Job Boards > LinkedIn")
    await tenant.prepare()

    assert tenant.app.status is ApplicationStatus.PENDING_REVIEW, tenant.app.failure_reason
    form = await get_prepared(tenant.db, tenant.app.id)
    assert form is not None
    [source] = [r for r in form.fill_report if r["label"] == "How Did You Hear About Us?"]
    assert source["ok"], source
    assert tenant.ats.workday.drafts[EMAIL]["source"] == "LinkedIn"


async def test_a_saved_step_this_tenant_does_not_list_falls_back_to_the_source_rule(
    tenant: Tenant, tmp_path: Path
) -> None:
    # Saved for Boeing's list; this tenant's Job Boards has no ClearanceJobs.
    answering_source(tenant, tmp_path, "Job Boards > ClearanceJobs")
    await tenant.prepare()

    assert tenant.app.status is ApplicationStatus.PENDING_REVIEW, tenant.app.failure_reason
    form = await get_prepared(tenant.db, tenant.app.id)
    assert form is not None
    [source] = [r for r in form.fill_report if r["label"] == "How Did You Hear About Us?"]
    assert source["ok"], source
    assert tenant.ats.workday.drafts[EMAIL]["source"] == "LinkedIn"
    # Review shows what the page holds, and the exact refill after approval finds it.
    fields, sheet = await tenant.form()
    [saved] = [a for a in sheet.answers if a.field_key == fields["How Did You Hear About Us?"].key]
    assert saved.value == "Job Boards > LinkedIn"
    assert "'ClearanceJobs' isn't under 'Job Boards' here" in saved.rationale

    await tenant.approve()
    tenant.settings = tenant.settings.model_copy(update={"apply_dry_run": True})
    assert await tenant.submit() is SubmitOutcome.DRY_RUN, tenant.app.failure_reason
    assert tenant.ats.workday.drafts[EMAIL]["source"] == "LinkedIn"


async def test_a_path_ends_where_a_menu_has_no_list_under_its_choice(
    tenant: Tenant, tmp_path: Path
) -> None:
    # Saved for CVS, given where "Company Careers Page" is a plain choice.
    answering_source(tenant, tmp_path, "Company Careers Page > CVS Careers")
    await tenant.prepare()

    assert tenant.app.status is ApplicationStatus.PENDING_REVIEW, tenant.app.failure_reason
    assert tenant.ats.workday.drafts[EMAIL]["source"] == "Company Careers Page"


async def test_a_field_of_study_that_lists_only_categories_is_picked_from_all(
    tenant: Tenant,
) -> None:
    # Boeing's popup holds "Partial List (First 500 Entries)" and "All", each opening the list.
    tenant.ats.workday.field_categories = True
    await tenant.prepare()

    assert tenant.app.status is ApplicationStatus.PENDING_REVIEW, tenant.app.failure_reason
    form = await get_prepared(tenant.db, tenant.app.id)
    assert form is not None
    [study] = [r for r in form.fill_report if r["label"] == "Field of Study"]
    assert study["ok"], study
    assert tenant.ats.workday.drafts[EMAIL]["education1_field"] == ["Computer Science"]


async def test_a_field_of_study_list_that_fails_to_load_is_opened_again(
    tenant: Tenant,
) -> None:
    # The fill's open drew a spinner for good after the list request failed once.
    tenant.ats.workday.field_categories = True
    tenant.ats.workday.field_list_busy = [2]
    await tenant.prepare()

    assert tenant.app.status is ApplicationStatus.PENDING_REVIEW, tenant.app.failure_reason
    form = await get_prepared(tenant.db, tenant.app.id)
    assert form is not None
    [study] = [r for r in form.fill_report if r["label"] == "Field of Study"]
    assert study["ok"], study
    assert tenant.ats.workday.drafts[EMAIL]["education1_field"] == ["Computer Science"]


async def test_a_field_of_study_list_that_never_loads_stops_quickly(
    tenant: Tenant,
) -> None:
    tenant.ats.workday.field_categories = True
    tenant.ats.workday.field_list_busy = [2, 3, 4]
    await tenant.prepare()

    assert tenant.app.status is ApplicationStatus.NEEDS_HUMAN
    form = await get_prepared(tenant.db, tenant.app.id)
    assert form is not None
    [study] = [r for r in form.fill_report if r["label"] == "Field of Study"]
    assert not study["ok"], study
    assert "list didn't load" in str(study), study


async def test_a_field_of_study_list_without_the_major_takes_its_family_name(
    tenant: Tenant,
) -> None:
    # Clark's flat list of 351 has no "Computer Science"; "Computer and Information Science" is it.
    tenant.ats.workday.field_flat_list = True
    await tenant.prepare()

    assert tenant.app.status is ApplicationStatus.PENDING_REVIEW, tenant.app.failure_reason
    form = await get_prepared(tenant.db, tenant.app.id)
    assert form is not None
    [study] = [r for r in form.fill_report if r["label"] == "Field of Study"]
    assert study["ok"], study
    assert tenant.ats.workday.drafts[EMAIL]["education1_field"] == [
        "Computer and Information Science"
    ]
    # Review shows what the page holds, and the exact refill after approval finds it.
    fields, sheet = await tenant.form()
    [saved] = [a for a in sheet.answers if a.field_key == fields["Field of Study"].key]
    assert saved.value == "Computer and Information Science"
    assert "'Computer Science' isn't in this list" in saved.rationale

    await tenant.approve()
    tenant.ats.workday.drafts[EMAIL]["education1_field"] = []
    tenant.settings = tenant.settings.model_copy(update={"apply_dry_run": True})
    assert await tenant.submit() is SubmitOutcome.DRY_RUN, tenant.app.failure_reason
    assert tenant.ats.workday.drafts[EMAIL]["education1_field"] == [
        "Computer and Information Science"
    ]


async def test_a_recheck_keeps_the_family_pick_an_earlier_run_made(tenant: Tenant) -> None:
    # The pill left by the first run covers the box, so a second prepare reads no options.
    tenant.ats.workday.field_flat_list = True
    await tenant.prepare()
    assert tenant.ats.workday.drafts[EMAIL]["education1_field"] == [
        "Computer and Information Science"
    ]
    await tenant.prepare()

    assert tenant.app.status is ApplicationStatus.PENDING_REVIEW, tenant.app.failure_reason
    form = await get_prepared(tenant.db, tenant.app.id)
    assert form is not None
    [study] = [r for r in form.fill_report if r["label"] == "Field of Study"]
    assert study["ok"], study
    assert tenant.ats.workday.drafts[EMAIL]["education1_field"] == [
        "Computer and Information Science"
    ]


async def test_a_saved_choice_that_opens_more_goes_on_to_the_source_rule_pick(
    tenant: Tenant, tmp_path: Path
) -> None:
    # What the source rule answers on Maxar's, Truist's and others: a top-level choice whose
    # own list holds the board. The error text for a menu with no fallbacks is in test_adapters.
    answering_source(tenant, tmp_path, "Job Boards")
    await tenant.prepare()

    assert tenant.app.status is ApplicationStatus.PENDING_REVIEW, tenant.app.failure_reason
    form = await get_prepared(tenant.db, tenant.app.id)
    assert form is not None
    [source] = [r for r in form.fill_report if r["label"] == "How Did You Hear About Us?"]
    assert source["ok"], source
    assert tenant.ats.workday.drafts[EMAIL]["source"] == "LinkedIn"
    fields, sheet = await tenant.form()
    [saved] = [a for a in sheet.answers if a.field_key == fields["How Did You Hear About Us?"].key]
    assert saved.value == "Job Boards > LinkedIn"
    assert "'Job Boards' opens more choices here" in saved.rationale

    await tenant.approve()
    tenant.settings = tenant.settings.model_copy(update={"apply_dry_run": True})
    assert await tenant.submit() is SubmitOutcome.DRY_RUN, tenant.app.failure_reason
    assert tenant.ats.workday.drafts[EMAIL]["source"] == "LinkedIn"


async def test_a_saved_choice_whose_list_is_one_row_takes_that_row(
    tenant: Tenant, tmp_path: Path
) -> None:
    # Elevance's "Careers Page" opens a list of only "Careers at Elevance Health".
    tenant.ats.workday.source_options = [
        "Career Fair",
        "Careers Page",
        "Other",
        "Social Media/Job Board",
    ]
    tenant.ats.workday.source_more = {"Careers Page": ["Careers at Acme Robotics"]}
    answering_source(tenant, tmp_path, "Careers Page")
    await tenant.prepare()

    assert tenant.app.status is ApplicationStatus.PENDING_REVIEW, tenant.app.failure_reason
    form = await get_prepared(tenant.db, tenant.app.id)
    assert form is not None
    [source] = [r for r in form.fill_report if r["label"] == "How Did You Hear About Us?"]
    assert source["ok"], source
    assert tenant.ats.workday.drafts[EMAIL]["source"] == "Careers at Acme Robotics"
    fields, sheet = await tenant.form()
    [saved] = [a for a in sheet.answers if a.field_key == fields["How Did You Hear About Us?"].key]
    assert saved.value == "Careers Page > Careers at Acme Robotics"

    await tenant.approve()
    tenant.settings = tenant.settings.model_copy(update={"apply_dry_run": True})
    assert await tenant.submit() is SubmitOutcome.DRY_RUN, tenant.app.failure_reason
    assert tenant.ats.workday.drafts[EMAIL]["source"] == "Careers at Acme Robotics"


async def test_a_job_sites_row_goes_on_to_linkedin_in_its_list(tenant: Tenant) -> None:
    # AeroVironment's rows bar the first and last, as this menu draws four at a time; no top row
    # names a board, and "Career Websites" might be its own site or might not.
    tenant.ats.workday.source_options = [
        "Career Websites",
        "Employee Referral",
        "Job Fair",
        "Job Sites",
    ]
    tenant.ats.workday.source_more = {
        "Career Websites": ["Acme Robotics Careers", "LinkedIn"],
        "Job Sites": ["Glassdoor", "Indeed", "LinkedIn", "Monster"],
    }
    await tenant.prepare()

    assert tenant.app.status is ApplicationStatus.PENDING_REVIEW, tenant.app.failure_reason
    form = await get_prepared(tenant.db, tenant.app.id)
    assert form is not None
    [source] = [r for r in form.fill_report if r["label"] == "How Did You Hear About Us?"]
    assert source["ok"], source
    assert tenant.ats.workday.drafts[EMAIL]["source"] == "LinkedIn"
    fields, sheet = await tenant.form()
    [saved] = [a for a in sheet.answers if a.field_key == fields["How Did You Hear About Us?"].key]
    assert saved.value == "Job Sites > LinkedIn"


# The tenant's real list had 12 rows, every one opening a list; this menu draws only four.
_SOURCE_ROWS = ["Job Board - Asia", "Job Board - Europe", "Other", "Social Media"]


async def test_a_source_list_with_nothing_to_take_steps_back_to_other(tenant: Tenant) -> None:
    # Every row of this tenant's list opens a list of its own. "Social Media", the rule's pick,
    # holds only sites that would state a false source, so the walk backs out to "Other". What
    # "Other" opens wasn't captured: its one row is assumed.
    tenant.ats.workday.source_options = _SOURCE_ROWS
    tenant.ats.workday.source_more = {
        "Social Media": ["Facebook", "Instagram", "Twitter", "We Chat"],
        "Other": ["Other"],
    }
    await tenant.prepare()

    assert tenant.app.status is ApplicationStatus.PENDING_REVIEW, tenant.app.failure_reason
    form = await get_prepared(tenant.db, tenant.app.id)
    assert form is not None
    [source] = [r for r in form.fill_report if r["label"] == "How Did You Hear About Us?"]
    assert source["ok"], source
    assert tenant.ats.workday.drafts[EMAIL]["source"] == "Other"
    fields, sheet = await tenant.form()
    [saved] = [a for a in sheet.answers if a.field_key == fields["How Did You Hear About Us?"].key]
    assert saved.value == "Other > Other"
    assert saved.rationale is not None
    assert "'Social Media'" in saved.rationale

    await tenant.approve()
    tenant.settings = tenant.settings.model_copy(update={"apply_dry_run": True})
    assert await tenant.submit() is SubmitOutcome.DRY_RUN, tenant.app.failure_reason
    assert tenant.ats.workday.drafts[EMAIL]["source"] == "Other"


async def test_a_source_list_with_nothing_to_take_steps_back_to_a_plain_other_row(
    tenant: Tenant,
) -> None:
    tenant.ats.workday.source_options = _SOURCE_ROWS
    tenant.ats.workday.source_more = {
        "Social Media": ["Facebook", "Instagram", "Twitter", "We Chat"]
    }
    await tenant.prepare()

    assert tenant.app.status is ApplicationStatus.PENDING_REVIEW, tenant.app.failure_reason
    assert tenant.ats.workday.drafts[EMAIL]["source"] == "Other"
    fields, sheet = await tenant.form()
    [saved] = [a for a in sheet.answers if a.field_key == fields["How Did You Hear About Us?"].key]
    assert saved.value == "Other"
    assert saved.rationale is not None
    assert "'Social Media'" in saved.rationale

    await tenant.approve()
    tenant.settings = tenant.settings.model_copy(update={"apply_dry_run": True})
    assert await tenant.submit() is SubmitOutcome.DRY_RUN, tenant.app.failure_reason
    assert tenant.ats.workday.drafts[EMAIL]["source"] == "Other"


async def test_a_source_list_whose_other_row_is_also_a_dead_end_stops(tenant: Tenant) -> None:
    tenant.ats.workday.source_options = _SOURCE_ROWS
    tenant.ats.workday.source_more = {
        "Social Media": ["Facebook", "Instagram", "Twitter", "We Chat"],
        "Other": ["Billboard", "Radio"],
    }
    await tenant.prepare()

    assert tenant.app.status is ApplicationStatus.NEEDS_HUMAN
    form = await get_prepared(tenant.db, tenant.app.id)
    assert form is not None
    [source] = [r for r in form.fill_report if r["label"] == "How Did You Hear About Us?"]
    assert not source["ok"]
    assert "Facebook" in source["error"]
    assert "Billboard" in source["error"]
    assert "source" not in tenant.ats.workday.drafts.get(EMAIL, {})


@pytest.mark.parametrize(
    ("options", "more", "saved", "expected"),
    [
        # Aerospace's own-site row opens its web address and a talent network.
        (
            ["Acme Robotics Website", "Campus Recruiting", "Employee Referral", "Internet/Social"],
            {"Acme Robotics Website": ["acmerobotics.com", "Acme Talent Network"]},
            "Acme Robotics Website",
            "acmerobotics.com",
        ),
        # TSC's row opens a list of one row that repeats the parent.
        (
            ["Career Fair", "Career Websites", "Employee Referral", "Acme Robotics Career Page"],
            {"Acme Robotics Career Page": ["Acme Robotics Career Page"]},
            "Acme Robotics Career Page",
            "Acme Robotics Career Page",
        ),
        # Clarivate's bare "Website" opens a long list with LinkedIn in it.
        (
            ["Event or Professional Association", "Recruitment Team", "Referrals", "Website"],
            {
                "Website": [
                    "Beyond",
                    "Corporate Website",
                    "LinkedIn",
                    "Other Website",
                    "ZipRecruiter",
                ]
            },
            "Website",
            "Corporate Website",
        ),
    ],
)
async def test_a_saved_own_site_choice_takes_the_row_naming_the_same_site(
    tenant: Tenant,
    tmp_path: Path,
    *,
    options: list[str],
    more: dict[str, list[str]],
    saved: str,
    expected: str,
) -> None:
    tenant.ats.workday.source_options = options
    tenant.ats.workday.source_more = more
    answering_source(tenant, tmp_path, saved)
    await tenant.prepare()

    assert tenant.app.status is ApplicationStatus.PENDING_REVIEW, tenant.app.failure_reason
    form = await get_prepared(tenant.db, tenant.app.id)
    assert form is not None
    [source] = [r for r in form.fill_report if r["label"] == "How Did You Hear About Us?"]
    assert source["ok"], source
    assert tenant.ats.workday.drafts[EMAIL]["source"] == expected
    fields, sheet = await tenant.form()
    [kept] = [a for a in sheet.answers if a.field_key == fields["How Did You Hear About Us?"].key]
    assert kept.value == f"{saved} > {expected}"

    await tenant.approve()
    tenant.settings = tenant.settings.model_copy(update={"apply_dry_run": True})
    assert await tenant.submit() is SubmitOutcome.DRY_RUN, tenant.app.failure_reason
    assert tenant.ats.workday.drafts[EMAIL]["source"] == expected


async def test_a_menu_whose_walk_fails_is_closed_for_the_questions_under_it(
    tenant: Tenant, tmp_path: Path
) -> None:
    # A Job Boards list with no board Teky knows and no "Other" row to fall back on.
    tenant.ats.workday.source_boards = ["irishjobs", "Monster", "B1", "B2", "B3", "B4"]
    answering_source(tenant, tmp_path, "Job Boards")
    await tenant.prepare()

    assert tenant.app.status is ApplicationStatus.NEEDS_HUMAN
    form = await get_prepared(tenant.db, tenant.app.id)
    assert form is not None
    [source] = [r for r in form.fill_report if r["label"] == "How Did You Hear About Us?"]
    assert "'Job Boards' opens more choices: irishjobs, Monster, B1, B2, B3, B4" in source["error"]
    # The menu was closed again, so the questions under it still took their answers.
    assert [r["label"] for r in form.fill_report if not r["ok"]] == ["How Did You Hear About Us?"]


async def test_workdays_read_of_the_resume_is_left_as_it_is(tenant: Tenant) -> None:
    # A resume with no jobs for Teky to add, on a tenant that reads one into an entry itself.
    tenant.ats.workday.parses_resume = True
    tenant.master = tenant.master.model_copy(update={"experience": []})
    await tenant.prepare()

    fields, sheet = await tenant.form()
    answers = {a.field_key: a for a in sheet.answers}
    assert answers[fields["Job Title"].key].value == "Software Engineering Intern"
    assert answers[fields["Job Title"].key].source == "resume"
    # The date it left empty is no job on the resume's, so it waits for a person.
    assert tenant.app.status is ApplicationStatus.NEEDS_HUMAN
    assert fields["From"].key in applying.missing_required(list(fields.values()), sheet)


async def test_a_wrong_value_left_in_an_entry_is_put_right(tenant: Tenant) -> None:
    """CVS's draft kept an earlier run's mistakes: "No" for the company, the home address for
    the location. The resume's own values take their place."""
    await tenant.prepare()
    draft = tenant.ats.workday.drafts[EMAIL]
    draft |= {"work1_company": "No", "work1_location": "Columbus, OH"}
    await tenant.prepare()

    assert tenant.app.status is ApplicationStatus.PENDING_REVIEW, tenant.app.failure_reason
    fixed = tenant.ats.workday.drafts[EMAIL]
    assert (fixed["work1_company"], fixed["work1_location"]) == ("Cobalt Labs", "Chicago, IL")


async def test_a_section_left_short_stops_the_run(
    tenant: Tenant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An entry the resume has and the page won't take is never passed over in silence."""

    async def adds_nothing(*_: object) -> int | None:
        return None

    monkeypatch.setattr(WorkdayAdapter, "_entries_after", adds_nothing)
    await tenant.prepare()

    assert tenant.app.status is ApplicationStatus.NEEDS_HUMAN
    assert "Work Experience has 0 of the 3 on the resume" in (tenant.app.failure_reason or "")


async def test_a_page_workday_keeps_says_what_it_said(
    tenant: Tenant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """CVS lists a page's errors under "Errors Found" and by each field, not as errorMessage."""

    async def takes_nothing(_: WorkdayAdapter, page: Page, field: FormField, *__: object) -> str:
        return "05/2024"

    monkeypatch.setattr(WorkdayAdapter, "_fill_date", takes_nothing)
    await tenant.prepare()

    assert tenant.app.status is ApplicationStatus.NEEDS_HUMAN
    assert "Workday kept My Experience: " in (tenant.app.failure_reason or "")
    assert "The field From is required and must have a value." in (tenant.app.failure_reason or "")


async def test_languages_and_a_gpa_kept_back(tenant: Tenant, tmp_path: Path) -> None:
    profile = (FIXTURES / "profile.yaml").read_text()
    path = tmp_path / "profile.yaml"
    path.write_text(
        profile.replace('  gpa: "3.78"\n', '  gpa: "3.78"\n  gpa_only_when_required: true\n')
        + "languages:\n  - name: English\n    native: true\n"
    )
    tenant.settings = tenant.settings.model_copy(update={"profile_path": path})
    await tenant.prepare()

    assert tenant.app.status is ApplicationStatus.PENDING_REVIEW, tenant.app.failure_reason
    sent = tenant.ats.workday.drafts[EMAIL]
    assert sent["entries"]["language"] == 1
    assert sent["language1_language"] == "English"
    assert sent["language1_fluent"] is True
    assert sent["language1_reading"] == "5 - Native or Bilingual"
    # The GPA box is optional here, so it's left empty.
    assert not sent.get("education1_gpa")


async def test_a_language_level_slow_to_list_its_choices_is_still_answered(
    tenant: Tenant, tmp_path: Path
) -> None:
    """CVS's Speaking list once showed only "Select One" for seconds after it first opened."""
    path = tmp_path / "profile.yaml"
    languages = "languages:\n  - name: English\n    native: true\n"
    path.write_text((FIXTURES / "profile.yaml").read_text() + languages)
    tenant.settings = tenant.settings.model_copy(update={"profile_path": path})
    tenant.ats.workday.slow_levels = 3
    await tenant.prepare()

    fields, sheet = await tenant.form()
    [reading] = [f for f in fields.values() if f.key.endswith("--reading")]
    assert "5 - Native or Bilingual" in reading.options
    assert reading.key not in {u.field_key for u in sheet.unanswered}, sheet.unanswered
    assert tenant.app.status is ApplicationStatus.PENDING_REVIEW, tenant.app.failure_reason
    assert tenant.ats.workday.drafts[EMAIL]["language1_reading"] == "5 - Native or Bilingual"


async def test_a_skill_ticked_on_enter_is_not_clicked_off_again(tenant: Tenant) -> None:
    """Abbott's and Cadence's skills search ticked its only find on Enter; clicking that find
    unticked it, so only skills with several finds were left and Skills read back short."""
    tenant.ats.workday.popup_searches = True
    tenant.ats.workday.ticks_lone_match = True
    await tenant.prepare()

    assert tenant.app.status is ApplicationStatus.PENDING_REVIEW, tenant.app.failure_reason
    sent = tenant.ats.workday.drafts[EMAIL]
    # Python is the search's only find; Go also finds Golang and Google Ads.
    assert {"Python", "Go"} <= set(sent["skills"])
    assert "Google Ads" not in sent["skills"]
    form = await get_prepared(tenant.db, tenant.app.id)
    assert form is not None
    assert all(f["ok"] for f in form.fill_report), [f for f in form.fill_report if not f["ok"]]


async def test_a_search_popup_deaf_to_escape_is_closed_by_a_click_elsewhere(tenant: Tenant) -> None:
    """Cisco's School and Skills lists stayed open over the page: the Skills one covered Degree,
    and every search after it read that list's "No Items." as its own finds."""
    tenant.ats.workday.popup_searches = True
    await tenant.prepare()

    assert tenant.app.status is ApplicationStatus.PENDING_REVIEW, tenant.app.failure_reason
    sent = tenant.ats.workday.drafts[EMAIL]
    assert sent["education1_school"] == ["Northfield State University"]
    assert sent["education1_degree"] == "Bachelor's Degree"
    assert {"Python", "Go"} <= set(sent["skills"])
    assert "Google Ads" not in sent["skills"]
    form = await get_prepared(tenant.db, tenant.app.id)
    assert form is not None
    assert all(f["ok"] for f in form.fill_report), [f for f in form.fill_report if not f["ok"]]


async def test_a_sign_in_box_drawn_after_the_progress_bar_is_waited_for(tenant: Tenant) -> None:
    tenant.ats.workday.slow_sign_in = True
    await tenant.prepare()

    assert tenant.app.status is ApplicationStatus.PENDING_REVIEW, tenant.app.failure_reason
    assert tenant.ats.workday.created == [EMAIL]


async def test_pages_drawn_after_their_title_are_waited_for(tenant: Tenant) -> None:
    # Like CVS: the sign-in box and then every page come a moment after the progress bar.
    tenant.ats.workday.slow_sign_in = True
    tenant.ats.workday.slow_step = 1.5
    await tenant.prepare()

    assert tenant.app.status is ApplicationStatus.PENDING_REVIEW, tenant.app.failure_reason
    fields, _ = await tenant.form()
    assert {f.key.split(" :: ")[0] for f in fields.values()} == {
        "My Information",
        "My Experience",
        "Application Questions",
        "Voluntary Disclosures",
    }
    assert "Review" in tenant.last_steps[0]
    assert tenant.ats.workday.submitted == []

    await tenant.approve()
    tenant.settings = tenant.settings.model_copy(update={"apply_dry_run": False})
    assert await tenant.submit() is SubmitOutcome.SUBMITTED, tenant.app.failure_reason
    assert len(tenant.ats.workday.submitted) == 1


async def test_questions_drawn_after_the_footer_are_waited_for(tenant: Tenant) -> None:
    # Compassion's footer came before its questions; Teky read none and clicked Next.
    tenant.ats.workday.late_questions = 1.5
    await tenant.prepare()

    assert tenant.app.status is ApplicationStatus.PENDING_REVIEW, tenant.app.failure_reason
    fields, _ = await tenant.form()
    assert any(f.key.startswith("Application Questions") for f in fields.values())
    assert tenant.ats.workday.submitted == []


async def test_workdays_something_went_wrong_page_is_refreshed_once(tenant: Tenant) -> None:
    tenant.ats.workday.went_wrong = 1
    await tenant.prepare()

    assert tenant.app.status is ApplicationStatus.PENDING_REVIEW, tenant.app.failure_reason
    assert tenant.ats.workday.submitted == []


async def test_something_going_wrong_twice_goes_to_a_person(tenant: Tenant) -> None:
    tenant.ats.workday.went_wrong = 2
    await tenant.prepare()

    assert tenant.app.status is ApplicationStatus.NEEDS_HUMAN
    assert "something went wrong, even after a refresh" in (tenant.app.failure_reason or "")


async def test_a_page_that_never_finishes_drawing_goes_to_a_person(tenant: Tenant) -> None:
    tenant.ats.workday.slow_step = 60
    tenant.page_timeout_ms = 3000
    await tenant.prepare()

    assert tenant.app.status is ApplicationStatus.NEEDS_HUMAN
    assert tenant.app.failure_reason == "Workday never finished drawing My Information"
    assert tenant.ats.workday.submitted == []


@pytest.mark.parametrize("where", ["config", "page"])
async def test_a_rate_limited_workday_is_said_so_not_called_unopened(
    tenant: Tenant, where: str
) -> None:
    if where == "config":
        tenant.ats.workday.rate_limited = 429
    else:
        tenant.ats.workday.page_limited = 429
    tenant.page_timeout_ms = 3000
    await tenant.prepare()

    reason = tenant.app.failure_reason or ""
    assert tenant.app.status is ApplicationStatus.NEEDS_HUMAN
    assert f"{WORKDAY_BUSY} (HTTP 429)" in reason
    assert "didn't open its application form" not in reason
    assert tenant.ats.workday.submitted == []


async def test_a_workday_unavailable_on_startup_is_a_server_error_not_rate_limiting(
    tenant: Tenant,
) -> None:
    tenant.ats.workday.rate_limited = 503
    tenant.page_timeout_ms = 3000
    await tenant.prepare()

    reason = tenant.app.failure_reason or ""
    assert tenant.app.status is ApplicationStatus.NEEDS_HUMAN
    assert SERVER_ERROR.format(status=503) in reason
    assert WORKDAY_BUSY not in reason


async def test_a_stray_rate_limit_on_a_form_that_opened_blocks_nothing(tenant: Tenant) -> None:
    tenant.ats.workday.stray_limited = 429
    await tenant.prepare()

    assert tenant.app.status is ApplicationStatus.PENDING_REVIEW, tenant.app.failure_reason
    assert WORKDAY_BUSY not in (tenant.app.failure_reason or "")


async def test_an_emailed_link_slow_to_verify_is_waited_for(tenant: Tenant) -> None:
    # Signing in again before the link's page has heard back finds the account unverified.
    tenant.ats.workday.slow_verify = 2
    await tenant.prepare()

    assert tenant.app.status is ApplicationStatus.PENDING_REVIEW, tenant.app.failure_reason
    assert tenant.ats.workday.accounts[EMAIL]["verified"]


async def _account(tenant: Tenant) -> AtsAccount:
    account = await tenant.db.scalar(select(AtsAccount))
    assert account is not None
    await tenant.db.refresh(account)
    return account


async def _resent_recently(tenant: Tenant) -> None:
    """Teky asked Workday for a new link an hour ago, so it leaves the next one to the person."""
    async with tenant.sessions() as session, session.begin():
        account = await get_or_create(session, tenant.store.cipher, SITE, email=EMAIL)
        account.verify_resent_at = datetime.now(UTC) - timedelta(hours=1)


def _shots(tenant: Tenant, name: str) -> list[Path]:
    # Only a traced run keeps them.
    folder = artifacts_for(tenant.settings.artifacts_dir, tenant.app.id)
    return list(folder.glob(f"masked-*-sign-in-{name}.png"))


async def _old_unverified_account(
    tenant: Tenant, *, resent_at: datetime | None = None, reset_at: datetime | None = None
) -> None:
    """An account Teky made 8 days ago that Workday still has unverified, its one mail long
    expired."""
    workday = tenant.ats.workday
    workday.quiet_exists = True
    workday.link_ttl = timedelta(days=1)
    async with tenant.sessions() as session, session.begin():
        row = await get_or_create(session, tenant.store.cipher, "127.0.0.1", email=EMAIL)
        row.created_at = datetime.now(UTC) - timedelta(days=8)
        row.verify_resent_at = resent_at
        row.password_reset_at = reset_at
        password = tenant.store.cipher.decrypt(row.encrypted_password)
    workday.accounts[EMAIL] = {"password": password, "verified": False}
    workday._tokens["old"] = EMAIL
    workday._token_sent["old"] = datetime.now(UTC) - timedelta(days=8)
    workday.mail.append((EMAIL, "/workday/acme/activate/old"))
    workday.mail_sent.append(workday._token_sent["old"])


async def test_an_expired_emailed_link_is_not_taken_as_verified(tenant: Tenant) -> None:
    tenant.ats.workday.expire_links = True
    await tenant.prepare()

    assert tenant.app.status is ApplicationStatus.NEEDS_HUMAN
    reason = tenant.app.failure_reason or ""
    assert reason.startswith(VERIFY_EMAIL), reason
    assert "Resend Account Verification" in reason
    account = await _account(tenant)
    assert account.verified_at is None
    assert account.link_opened_at is not None


async def test_a_new_account_whose_email_isnt_found_yet_says_to_confirm_it_not_resend(
    tenant: Tenant, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def nothing_yet(
        tenant_name: str, since: datetime, *, reset: bool = False, **_: object
    ) -> None:
        return None

    monkeypatch.setattr(tenant, "inbox", nothing_yet)
    await tenant.prepare()

    assert tenant.app.status is ApplicationStatus.NEEDS_HUMAN
    reason = tenant.app.failure_reason or ""
    assert reason.startswith(VERIFY_EMAIL), reason
    assert VERIFY_EMAIL_SENT_HELP in reason
    assert "Resend Account Verification" not in reason
    account = await _account(tenant)
    assert account.link_opened_at is None
    assert account.verified_at is None
    assert tenant.ats.workday.created == [EMAIL]


async def test_a_new_account_email_missed_by_the_wait_is_never_read_on_a_later_run(
    tenant: Tenant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A re-prepare finds the account there already, so Workday mails nothing new and the
    first email is left to the person: the first stop says so rather than to wait."""

    async def nothing_yet(
        tenant_name: str, since: datetime, *, reset: bool = False, **_: object
    ) -> None:
        return None

    monkeypatch.setattr(tenant, "inbox", nothing_yet)
    await tenant.prepare()
    first = tenant.app.failure_reason or ""
    assert VERIFY_EMAIL_SENT_HELP in first
    assert "wait" not in VERIFY_EMAIL_SENT_HELP

    monkeypatch.undo()
    await _resent_recently(tenant)
    await tenant.prepare()

    assert tenant.app.status is ApplicationStatus.NEEDS_HUMAN
    reason = tenant.app.failure_reason or ""
    assert reason.startswith(VERIFY_EMAIL), reason
    assert "Resend Account Verification" in reason
    assert tenant.ats.workday.verify_calls == 0
    assert len(tenant.ats.workday.mail) == 1


async def test_a_new_account_reads_only_mail_from_after_its_create_click(tenant: Tenant) -> None:
    async with tenant.sessions() as session, session.begin():
        row = await get_or_create(session, tenant.store.cipher, "127.0.0.1", email=EMAIL)
        row.created_at = datetime.now(UTC) - timedelta(hours=1)
    before = datetime.now(UTC)

    await tenant.prepare()

    assert tenant.app.status is ApplicationStatus.PENDING_REVIEW, tenant.app.failure_reason
    assert tenant.ats.workday.created == [EMAIL]
    assert tenant.checked[0][1] >= before


async def test_a_new_accounts_mail_check_starts_at_its_create_click(tenant: Tenant) -> None:
    paced: list[datetime] = []

    async def pace() -> None:
        paced.append(datetime.now(UTC))

    tenant.pace = pace
    workday = tenant.ats.workday
    await tenant.prepare()

    assert tenant.app.status is ApplicationStatus.PENDING_REVIEW, tenant.app.failure_reason
    # The last pause before Create Account is the latest the click can have been.
    assert tenant.checked[0][1] >= max(t for t in paced if t <= workday.mail_sent[0])


async def test_the_emailed_links_page_text_is_logged(tenant: Tenant) -> None:
    with structlog.testing.capture_logs() as logs:
        await tenant.prepare()

    assert tenant.app.status is ApplicationStatus.PENDING_REVIEW, tenant.app.failure_reason
    [link] = [e for e in logs if e["event"] == "apply.workday_auth_view" and e["step"] == "link"]
    assert "has been verified" in link["text"]
    assert "/activate/" not in repr(logs)


async def test_a_later_run_after_an_opened_link_signs_in_without_creating_again(
    tenant: Tenant,
) -> None:
    tenant.ats.workday.expire_links = True
    await _resent_recently(tenant)
    await tenant.prepare()
    opened = (await _account(tenant)).link_opened_at
    assert opened is not None
    tenant.checked.clear()

    await tenant.prepare()

    assert tenant.ats.workday.created == [EMAIL]
    assert tenant.app.status is ApplicationStatus.NEEDS_HUMAN
    assert "Resend Account Verification" in (tenant.app.failure_reason or "")
    # Nothing was clicked this run that makes Workday send mail, so none is read.
    assert tenant.checked == []


@pytest.mark.parametrize("quiet_exists", [False, True])
async def test_an_old_unverified_account_never_opens_its_old_email(
    tenant: Tenant, quiet_exists: bool
) -> None:
    """Workday sends nothing on sign-in, nor for a Create Account on an address it already has,
    so the only mail is the one from when the account was made: too old to still work."""
    workday = tenant.ats.workday
    workday.quiet_exists = quiet_exists
    workday.link_ttl = timedelta(days=1)
    async with tenant.sessions() as session, session.begin():
        row = await get_or_create(session, tenant.store.cipher, "127.0.0.1", email=EMAIL)
        row.created_at = datetime.now(UTC) - timedelta(days=8)
        # Asked an hour ago, so Teky leaves it to the person this time.
        row.verify_resent_at = datetime.now(UTC) - timedelta(hours=1)
        password = tenant.store.cipher.decrypt(row.encrypted_password)
    workday.accounts[EMAIL] = {"password": password, "verified": False}
    workday._tokens["old"] = EMAIL
    workday._token_sent["old"] = datetime.now(UTC) - timedelta(days=8)
    workday.mail.append((EMAIL, "/workday/acme/activate/old"))
    workday.mail_sent.append(workday._token_sent["old"])

    await tenant.prepare()

    assert tenant.app.status is ApplicationStatus.NEEDS_HUMAN
    reason = tenant.app.failure_reason or ""
    assert reason.startswith(VERIFY_EMAIL), reason
    assert "Resend Account Verification" in reason
    assert workday.verify_calls == 0
    assert workday.resend_calls == 0
    assert tenant.checked == []
    account = await _account(tenant)
    assert account.link_opened_at is None
    assert account.verified_at is None


async def test_an_old_unverified_account_asks_workday_to_resend_and_opens_only_the_new_link(
    tenant: Tenant,
) -> None:
    workday = tenant.ats.workday
    await _old_unverified_account(tenant)
    before = datetime.now(UTC)

    await tenant.prepare()

    assert tenant.app.status is ApplicationStatus.PENDING_REVIEW, tenant.app.failure_reason
    assert workday.resend_calls == 1
    # The mail from 8 days ago is never opened; the one the click sent is.
    assert "old" in workday._tokens
    assert workday.verify_calls == 1
    assert tenant.checked
    assert all(since >= before for _, since in tenant.checked)
    account = await _account(tenant)
    assert account.verify_resent_at is not None
    assert account.verify_resent_at >= before
    assert account.verified_at is not None
    assert account.last_used_at is not None


async def test_a_resend_in_the_last_day_is_not_asked_again(tenant: Tenant) -> None:
    await _old_unverified_account(tenant, resent_at=datetime.now(UTC) - timedelta(hours=2))

    await tenant.prepare()

    assert tenant.app.status is ApplicationStatus.NEEDS_HUMAN
    reason = tenant.app.failure_reason or ""
    assert reason.startswith(VERIFY_EMAIL), reason
    assert resend_recent(SITE) in reason
    assert tenant.ats.workday.resend_calls == 0
    assert tenant.checked == []


async def test_a_resend_from_over_a_day_ago_is_asked_again(tenant: Tenant) -> None:
    await _old_unverified_account(tenant, resent_at=datetime.now(UTC) - timedelta(hours=25))

    await tenant.prepare()

    assert tenant.app.status is ApplicationStatus.PENDING_REVIEW, tenant.app.failure_reason
    assert tenant.ats.workday.resend_calls == 1


async def test_resend_stops_on_a_captcha(tenant: Tenant) -> None:
    workday = tenant.ats.workday
    await _old_unverified_account(tenant)
    workday.resend_captcha = True
    tenant.trace = True

    with structlog.testing.capture_logs() as logs:
        await tenant.prepare()

    assert tenant.app.status is ApplicationStatus.NEEDS_HUMAN
    assert workday.verify_calls == 0
    assert "old" in workday._tokens
    assert workday.resend_calls == 0
    assert tenant.checked == []
    # The click that showed it was Teky's day's one.
    assert (await _account(tenant)).verify_resent_at is not None
    assert _shots(tenant, "resend-captcha")
    [asked] = [e for e in logs if e["event"] == "apply.workday_resend_asked"]
    assert asked["clicked"] is True


async def test_resend_stops_on_a_captcha_before_the_click(
    tenant: Tenant, monkeypatch: pytest.MonkeyPatch
) -> None:
    workday = tenant.ats.workday
    await _old_unverified_account(tenant)
    tenant.trace = True
    real_stop = WorkdaySignIn._resend_stop

    async def then_a_captcha_appears(self: WorkdaySignIn, page: Page, login: Any) -> Any:
        stop = await real_stop(self, page, login)
        await page.evaluate(
            """() => {
              const box = document.querySelector("[data-automation-id=signInContent]");
              box.insertAdjacentHTML("beforeend", '<div class="h-captcha" data-sitekey="t"></div>');
            }"""
        )
        return stop

    monkeypatch.setattr(WorkdaySignIn, "_resend_stop", then_a_captcha_appears)

    with structlog.testing.capture_logs() as logs:
        await tenant.prepare()

    assert tenant.app.status is ApplicationStatus.NEEDS_HUMAN
    assert workday.resend_calls == 0
    assert workday.verify_calls == 0
    assert tenant.checked == []
    # Nothing was clicked, so no day's claim was spent.
    assert (await _account(tenant)).verify_resent_at is None
    assert _shots(tenant, "resend-captcha")
    assert not [e for e in logs if e["event"] == "apply.workday_resend_asked"]
    [seen] = [e for e in logs if e["event"] == "apply.workday_resend_captcha"]
    assert seen["clicked"] is False


async def test_a_captcha_on_the_verify_answer_stops_before_resend(tenant: Tenant) -> None:
    workday = tenant.ats.workday
    await _old_unverified_account(tenant)
    workday.resend_captcha_first = True
    tenant.trace = True

    await tenant.prepare()

    assert tenant.app.status is ApplicationStatus.NEEDS_HUMAN
    assert workday.resend_calls == 0
    assert workday.verify_calls == 0
    assert tenant.checked == []
    # Nothing was clicked, so no day's claim was spent.
    assert (await _account(tenant)).verify_resent_at is None
    # The sign-in reads the CAPTCHA before it reads the verify error, so Resend isn't reached.
    assert _shots(tenant, "answer")


async def test_resend_is_never_asked_where_teky_reset_the_password(tenant: Tenant) -> None:
    await _old_unverified_account(tenant, reset_at=datetime.now(UTC) - timedelta(days=3))

    await tenant.prepare()

    assert tenant.app.status is ApplicationStatus.NEEDS_HUMAN
    assert (tenant.app.failure_reason or "").startswith(VERIFY_EMAIL)
    assert tenant.ats.workday.resend_calls == 0
    assert (await _account(tenant)).verify_resent_at is None


async def test_a_resend_whose_mail_never_comes_says_teky_asked_for_one(
    tenant: Tenant, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def nothing_yet(
        tenant_name: str, since: datetime, *, reset: bool = False, **_: object
    ) -> None:
        return None

    await _old_unverified_account(tenant)
    monkeypatch.setattr(tenant, "inbox", nothing_yet)

    await tenant.prepare()

    assert tenant.app.status is ApplicationStatus.NEEDS_HUMAN
    reason = tenant.app.failure_reason or ""
    assert reason.startswith(VERIFY_EMAIL), reason
    assert resend_waiting(SITE) in reason
    assert tenant.ats.workday.resend_calls == 1
    assert tenant.ats.workday.verify_calls == 0


async def test_a_resend_workday_answers_with_an_error_is_said_so(tenant: Tenant) -> None:
    workday = tenant.ats.workday
    await _old_unverified_account(tenant)
    workday.resend_error = "Too many requests. Try again later."

    await tenant.prepare()

    assert tenant.app.status is ApplicationStatus.NEEDS_HUMAN
    reason = tenant.app.failure_reason or ""
    assert reason.startswith(VERIFY_EMAIL), reason
    assert "Workday answered: Too many requests" in reason
    assert workday.verify_calls == 0
    assert tenant.checked == []


async def test_a_resend_confirmation_drawn_as_an_error_is_taken_as_sent(tenant: Tenant) -> None:
    workday = tenant.ats.workday
    await _old_unverified_account(tenant)
    workday.resend_sent_as_error = True

    await tenant.prepare()

    assert tenant.app.status is ApplicationStatus.PENDING_REVIEW, tenant.app.failure_reason
    assert workday.resend_calls == 1
    assert workday.verify_calls == 1


async def test_sent_words_already_on_the_verify_page_are_not_taken_as_the_resend_answer(
    tenant: Tenant,
) -> None:
    workday = tenant.ats.workday
    await _old_unverified_account(tenant)
    workday.resend_hint = "Didn't get it? Check your inbox and spam folder."
    workday.resend_error = "Failed to resend verification email"

    await tenant.prepare()

    assert tenant.app.status is ApplicationStatus.NEEDS_HUMAN
    reason = tenant.app.failure_reason or ""
    assert "Workday answered: Failed to resend" in reason
    assert workday.resend_calls == 1
    assert tenant.checked == []


async def test_resend_is_not_asked_after_another_runs_reset_signs_in_to_verify(
    tenant: Tenant, monkeypatch: pytest.MonkeyPatch
) -> None:
    workday = tenant.ats.workday
    await _old_unverified_account(tenant)
    workday.slow_sign_in_answer = 1.0
    new_password = "Another-runs-reset-1!"
    # Workday already has the new password, so Teky's old one is refused.
    workday.accounts[EMAIL]["password"] = new_password
    real_login = AccountStore.login
    calls = 0

    async def login(store: AccountStore, site: str) -> Any:
        # The first read is the run's own; another run's reset lands before the refusal.
        nonlocal calls
        calls += 1
        if calls == 2:
            async with tenant.sessions() as session, session.begin():
                row = await get_or_create(session, tenant.store.cipher, SITE, email=EMAIL)
                row.encrypted_password = tenant.store.cipher.encrypt(new_password)
                row.password_reset_at = datetime.now(UTC) - timedelta(minutes=5)
        return await real_login(store, site)

    monkeypatch.setattr(AccountStore, "login", login)

    await tenant.prepare()

    assert tenant.app.status is ApplicationStatus.NEEDS_HUMAN
    assert (tenant.app.failure_reason or "").startswith(VERIFY_EMAIL)
    assert workday.resend_calls == 0
    # The old password was refused, then the new one reached the verify page.
    assert workday.sign_in_tries == 2
    assert calls == 3
    assert (await _account(tenant)).verify_resent_at is None


def _another_run_resets_at_second_read(
    tenant: Tenant, monkeypatch: pytest.MonkeyPatch, new_password: str
) -> list[int]:
    """The first login read is the run's own; another run's reset lands before the next."""
    real_login = AccountStore.login
    calls = [0]

    async def login(store: AccountStore, site: str) -> Any:
        calls[0] += 1
        if calls[0] == 2:
            async with tenant.sessions() as session, session.begin():
                row = await get_or_create(session, tenant.store.cipher, SITE, email=EMAIL)
                row.encrypted_password = tenant.store.cipher.encrypt(new_password)
                row.password_reset_at = datetime.now(UTC) - timedelta(minutes=5)
        return await real_login(store, site)

    monkeypatch.setattr(AccountStore, "login", login)
    return calls


async def test_a_redrawn_old_refusal_is_not_read_as_the_answer(
    tenant: Tenant, monkeypatch: pytest.MonkeyPatch
) -> None:
    workday = tenant.ats.workday
    await _old_unverified_account(tenant)
    workday.slow_sign_in_answer = 1.0
    workday.redraw_while_signing_in = True
    new_password = "Another-runs-reset-1!"
    workday.accounts[EMAIL]["password"] = new_password
    calls = _another_run_resets_at_second_read(tenant, monkeypatch, new_password)

    await tenant.prepare()

    assert tenant.app.status is ApplicationStatus.NEEDS_HUMAN
    assert (tenant.app.failure_reason or "").startswith(VERIFY_EMAIL)
    assert workday.resend_calls == 0
    assert workday.sign_in_tries == 2
    assert calls[0] == 3


async def test_a_slow_answer_after_another_runs_reset_is_not_read_from_the_old_refusal(
    tenant: Tenant, monkeypatch: pytest.MonkeyPatch
) -> None:
    workday = tenant.ats.workday
    await _old_unverified_account(tenant)
    tenant.settle_ms = 500
    workday.slow_sign_in_answer = 1.5
    new_password = "Another-runs-reset-1!"
    workday.accounts[EMAIL]["password"] = new_password
    calls = _another_run_resets_at_second_read(tenant, monkeypatch, new_password)

    await tenant.prepare()

    assert tenant.app.status is ApplicationStatus.NEEDS_HUMAN
    assert (tenant.app.failure_reason or "").startswith(VERIFY_EMAIL)
    assert workday.resend_calls == 0
    assert workday.sign_in_tries == 2
    assert calls[0] == 3


async def test_the_same_refusal_twice_is_still_a_refusal(
    tenant: Tenant, monkeypatch: pytest.MonkeyPatch
) -> None:
    workday = tenant.ats.workday
    await _old_unverified_account(tenant)
    tenant.page_timeout_ms = 3000
    # The other run's fresh password is wrong too, so both tries get the same words back.
    workday.accounts[EMAIL]["password"] = "Neither-of-these-1!"
    _another_run_resets_at_second_read(tenant, monkeypatch, "Another-runs-reset-1!")

    await tenant.prepare()

    assert tenant.app.status is ApplicationStatus.NEEDS_HUMAN
    assert workday.sign_in_tries == 2
    reason = tenant.app.failure_reason or ""
    assert "wouldn't sign in with the account Teky made for it" in reason
    assert "wrong email address or password" in reason


async def test_resend_is_not_clicked_where_the_verify_page_has_no_email_box(
    tenant: Tenant,
) -> None:
    workday = tenant.ats.workday
    await _old_unverified_account(tenant)
    workday.resend_no_email_box = True
    tenant.page_timeout_ms = 3000

    await tenant.prepare()

    assert tenant.app.status is ApplicationStatus.NEEDS_HUMAN
    reason = tenant.app.failure_reason or ""
    assert reason.startswith(VERIFY_EMAIL), reason
    assert workday.resend_calls == 0
    assert (await _account(tenant)).verify_resent_at is None


async def test_resend_is_not_clicked_where_workday_shows_no_resend_button(
    tenant: Tenant,
) -> None:
    workday = tenant.ats.workday
    await _old_unverified_account(tenant)
    workday.resend_no_button = True

    await tenant.prepare()

    assert tenant.app.status is ApplicationStatus.NEEDS_HUMAN
    reason = tenant.app.failure_reason or ""
    assert reason.startswith(VERIFY_EMAIL), reason
    assert "Resend Account Verification" in reason
    assert workday.resend_calls == 0
    assert (await _account(tenant)).verify_resent_at is None


async def test_a_resend_skipped_for_a_missing_button_says_why(tenant: Tenant) -> None:
    workday = tenant.ats.workday
    await _old_unverified_account(tenant)
    workday.resend_no_button = True

    with structlog.testing.capture_logs() as logs:
        await tenant.prepare()

    [skipped] = [e for e in logs if e["event"] == "apply.workday_resend_skipped"]
    assert skipped["why"] == "no_button"
    assert skipped["tenant"] == SITE
    assert workday.resend_calls == 0
    answer = next(
        e for e in logs if e["event"] == "apply.workday_auth_controls" and e["step"] == "answer"
    )
    assert "email" in answer["inputs"]
    assert not any("resendAccountVerificationLink" in c for c in answer["clickables"])
    assert EMAIL not in repr(answer)


async def test_an_old_unverified_account_on_workdays_own_sign_in_page_says_to_resend(
    tenant: Tenant,
) -> None:
    """Making the account again leads to Workday's own sign-in page, where it's no telling if a
    mail was sent: Teky waits for one from after its click, and when none comes, says to
    ask for a new link, not that one was just sent."""
    workday = tenant.ats.workday
    workday.quiet_exists, workday.own_sign_in_page = True, True
    workday.link_ttl = timedelta(days=1)
    async with tenant.sessions() as session, session.begin():
        row = await get_or_create(session, tenant.store.cipher, "127.0.0.1", email=EMAIL)
        row.created_at = datetime.now(UTC) - timedelta(days=8)
        password = tenant.store.cipher.decrypt(row.encrypted_password)
    workday.accounts[EMAIL] = {"password": password, "verified": False}
    workday._tokens["old"] = EMAIL
    workday._token_sent["old"] = datetime.now(UTC) - timedelta(days=8)
    workday.mail.append((EMAIL, "/workday/acme/activate/old"))
    workday.mail_sent.append(workday._token_sent["old"])
    before = datetime.now(UTC)

    await tenant.prepare()

    assert tenant.app.status is ApplicationStatus.NEEDS_HUMAN
    reason = tenant.app.failure_reason or ""
    assert reason.startswith(VERIFY_EMAIL), reason
    assert "Resend Account Verification" in reason
    assert VERIFY_EMAIL_SENT_HELP not in reason
    assert workday.verify_calls == 0
    # Resend can't be reached from here; a mail may be on its way from Create.
    assert workday.resend_calls == 0
    assert tenant.checked
    assert all(since >= before for _, since in tenant.checked)
    account = await _account(tenant)
    assert account.link_opened_at is None
    assert account.verified_at is None


async def test_a_spent_emailed_link_is_not_opened_twice(tenant: Tenant) -> None:
    tenant.ats.workday.expire_links = True
    await _resent_recently(tenant)
    await tenant.prepare()
    [first] = tenant.ats.workday.mail
    verifies = tenant.ats.workday.verify_calls
    assert verifies == 1

    await tenant.prepare()

    assert tenant.ats.workday.mail == [first]
    assert tenant.ats.workday.verify_calls == verifies
    assert tenant.app.status is ApplicationStatus.NEEDS_HUMAN
    assert "Resend Account Verification" in (tenant.app.failure_reason or "")


async def test_an_emailed_link_whose_page_fails_to_load_still_counts_as_opened(
    tenant: Tenant, monkeypatch: pytest.MonkeyPatch
) -> None:
    goto = WorkdaySignIn._goto

    async def opens_then_fails(self: WorkdaySignIn, page: Page, url: str) -> Any:
        response = await goto(self, page, url)
        if "/activate/" in url:
            raise PlaywrightError("Timeout 30000ms exceeded")
        return response

    monkeypatch.setattr(WorkdaySignIn, "_goto", opens_then_fails)
    await tenant.prepare()

    assert tenant.ats.workday.mail
    assert (await _account(tenant)).link_opened_at is not None


async def test_an_emailed_link_counts_as_opened_before_its_page_is_asked_for(
    tenant: Tenant, monkeypatch: pytest.MonkeyPatch
) -> None:
    goto = WorkdaySignIn._goto
    seen: list[datetime | None] = []

    async def reads_the_row_first(self: WorkdaySignIn, page: Page, url: str) -> Any:
        if "/activate/" in url:
            seen.append((await _account(tenant)).link_opened_at)
        return await goto(self, page, url)

    monkeypatch.setattr(WorkdaySignIn, "_goto", reads_the_row_first)
    await tenant.prepare()

    assert tenant.ats.workday.mail
    assert seen
    assert all(opened is not None for opened in seen)


async def test_the_password_and_emailed_link_stay_out_of_the_trace(tenant: Tenant) -> None:
    tenant.trace = True
    await tenant.prepare()

    assert tenant.app.status is ApplicationStatus.PENDING_REVIEW, tenant.app.failure_reason
    password = tenant.ats.workday.accounts[EMAIL]["password"]
    [(_, link)] = tenant.ats.workday.mail
    token = link.rsplit("/", 1)[1]
    traces = sorted(artifacts_for(tenant.settings.artifacts_dir, tenant.app.id).glob("trace-*"))
    # Before the account was made, between making it and opening the link, and the wizard.
    assert len(traces) == 3, traces
    for trace in traces:
        with zipfile.ZipFile(trace) as archive:
            blob = b"".join(archive.read(name) for name in archive.namelist())
        assert password.encode() not in blob, trace.name
        assert json.dumps(password)[1:-1].encode() not in blob, trace.name
        assert token.encode() not in blob, trace.name
    # The wizard's pages were traced.
    assert b"Voluntary Disclosures" in blob
    # Where the trace was off, a screenshot with every box blacked out is all that's kept.
    shots = sorted(artifacts_for(tenant.settings.artifacts_dir, tenant.app.id).glob("masked-*"))
    assert [s.name.split("-sign-in-")[1] for s in shots] == [
        "creating.png",
        "answer.png",
        "link.png",
        "with-password.png",
        "answer.png",
    ]


async def test_every_field_and_every_next_gets_a_pause_of_its_own(tenant: Tenant) -> None:
    log: list[str] = []

    async def pace() -> None:
        log.append("pace")

    class Logged(WorkdayAdapter):
        async def _fill_one(self, page: Page, field: FormField, *args: Any, **kw: Any) -> Any:
            log.append("fill")
            return await super()._fill_one(page, field, *args, **kw)

        async def _type(self, page: Page, selector: str, text: str) -> None:
            log.append("type")
            await super()._type(page, selector, text)

        async def next_step(self, page: Page) -> bool:
            log.append("next")
            moved = await super().next_step(page)
            log.append("moved" if moved else "stayed")
            return moved

    tenant.adapter_class, tenant.pace = Logged, pace
    await tenant.prepare()
    assert tenant.app.status is ApplicationStatus.PENDING_REVIEW, tenant.app.failure_reason

    # Each box filled or typed in is followed by a pause before anything else happens...
    acts = [i for i, e in enumerate(log) if e in ("fill", "type")]
    assert len(acts) > 20
    assert all(log[i + 1] == "pace" for i in acts), log
    # ...and each click on Next comes after one.
    moves = [i for i, e in enumerate(log) if e == "moved"]
    assert len(moves) == 4
    for i in moves:
        start = max(j for j in range(i) if log[j] == "next")
        assert "pace" in log[start:i], log


async def test_a_dry_run_signs_in_again_and_stops_at_review(tenant: Tenant) -> None:
    await tenant.prepare()
    await tenant.approve()
    tenant.settings = tenant.settings.model_copy(update={"apply_dry_run": True})

    assert await tenant.submit() is SubmitOutcome.DRY_RUN, tenant.app.failure_reason
    workday = tenant.ats.workday
    # The account made on the first visit is the one signed in with on the second.
    assert workday.created == [EMAIL]
    assert workday.sign_ins == [EMAIL, EMAIL]
    assert workday.submitted == []
    assert tenant.app.applied_at is None


async def test_a_box_with_a_new_random_id_each_visit_is_the_same_question(tenant: Tenant) -> None:
    # The mock's SMS Opt-in, like CVS's, has a new random id every time it's drawn.
    await tenant.prepare()
    fields, _ = await tenant.form()
    assert fields["SMS Opt-in"].key.endswith('[data-automation-id="phone-sms-opt-in"]')
    await tenant.approve()
    tenant.settings = tenant.settings.model_copy(update={"apply_dry_run": True})

    assert await tenant.submit() is SubmitOutcome.DRY_RUN, tenant.app.failure_reason


async def test_a_box_with_a_random_id_is_checked_and_unchecked_as_answered(
    tenant: Tenant,
) -> None:
    async def answer_sms(value: list[str]) -> None:
        fields, _ = await tenant.form()
        key = fields["SMS Opt-in"].key
        await edit_answers(tenant.db, tenant.app, [AnswerEdit(field_key=key, value=value)])
        await tenant.prepare()
        assert tenant.app.status is ApplicationStatus.PENDING_REVIEW, tenant.app.failure_reason
        form = await get_prepared(tenant.db, tenant.app.id)
        assert form is not None
        [sms] = [r for r in form.fill_report if r["label"] == "SMS Opt-in"]
        assert sms["ok"], sms

    await tenant.prepare()
    await answer_sms(["SMS Opt-in"])
    assert tenant.ats.workday.drafts[EMAIL]["sms"] is True
    # Left unchecked, a box the draft already has checked is unchecked.
    await answer_sms([])
    assert tenant.ats.workday.drafts[EMAIL]["sms"] is False

    await answer_sms(["SMS Opt-in"])
    await tenant.approve()
    tenant.settings = tenant.settings.model_copy(update={"apply_dry_run": False})
    assert await tenant.submit() is SubmitOutcome.SUBMITTED, tenant.app.failure_reason
    [sent] = tenant.ats.workday.submitted
    assert sent["sms"] is True


@pytest.mark.parametrize(
    ("title", "button"),
    [("Review and Submit", "Submit"), ("Review", "Submit My Application")],
)
async def test_a_differently_worded_review_page_is_not_submitted_by_prepare(
    tenant: Tenant, title: str, button: str
) -> None:
    tenant.ats.workday.review_title, tenant.ats.workday.submit_text = title, button
    await tenant.prepare()

    assert tenant.app.status is ApplicationStatus.PENDING_REVIEW, tenant.app.failure_reason
    assert tenant.ats.workday.submitted == []
    assert title in tenant.last_steps[0]

    # And once approved, that page's button is the one submit clicks.
    await tenant.approve()
    tenant.settings = tenant.settings.model_copy(update={"apply_dry_run": False})
    assert await tenant.submit() is SubmitOutcome.SUBMITTED, tenant.app.failure_reason
    assert len(tenant.ats.workday.submitted) == 1


async def test_a_footer_button_that_doesnt_say_next_is_left_alone(tenant: Tenant) -> None:
    tenant.ats.workday.review_title, tenant.ats.workday.submit_text = "Summary", "Finish"
    await tenant.prepare()

    assert tenant.ats.workday.submitted == []
    assert tenant.app.status is ApplicationStatus.NEEDS_HUMAN
    assert tenant.app.failure_reason is not None
    assert "'Finish'" in tenant.app.failure_reason


async def test_an_approved_application_is_submitted_from_review(tenant: Tenant) -> None:
    await tenant.prepare()
    await tenant.approve()
    tenant.settings = tenant.settings.model_copy(update={"apply_dry_run": False})

    assert await tenant.submit() is SubmitOutcome.SUBMITTED, tenant.app.failure_reason
    [sent] = tenant.ats.workday.submitted
    assert sent["email"] == EMAIL
    assert (sent["firstName"], sent["lastName"]) == ("Jordan", "Rivera")
    assert (sent["country"], sent["state"], sent["city"]) == (
        "United States of America",
        "Ohio",
        "Columbus",
    )
    assert sent["source"] == "Company Careers Page"
    assert sent["deviceType"] == "Mobile"
    assert sent["phone"] == "(555) 014-2290"
    assert (sent["authorized"], sent["sponsorship"]) == ("Yes", "No")
    assert sent["startDate"] == "6/1/2026"
    assert sent["veteran"] == "I am not a protected veteran"
    assert sent["gender"] == "I do not wish to answer"
    # Uploaded once: the draft already had it on the second visit.
    assert sent["resume"] == "Jordan Rivera Resume.pdf"
    assert (sent["work1_jobTitle"], sent["work1_from"]) == (
        "Software Engineering Intern, Platform",
        "5/2025",
    )
    assert tenant.ats.workday.created == [EMAIL]
    form = await get_prepared(tenant.db, tenant.app.id)
    assert form is not None
    await tenant.db.refresh(form)
    assert form.confirmation_text
    assert "Application Submitted" in form.confirmation_text


async def test_thanks_on_the_review_page_is_no_confirmation(tenant: Tenant) -> None:
    tenant.ats.workday.review_note = THANKS
    await tenant.prepare()
    await tenant.approve()
    tenant.settings = tenant.settings.model_copy(update={"apply_dry_run": False})
    tenant.ats.workday.refuse_submit = True
    tenant.submit_timeout_s = 3

    assert await tenant.submit() is SubmitOutcome.NEEDS_HUMAN
    assert tenant.ats.workday.submitted == []
    assert tenant.app.failure_reason == (
        "no confirmation after clicking submit; check whether it went through"
    )


async def test_a_captcha_on_create_account_goes_to_a_person(tenant: Tenant) -> None:
    tenant.ats.workday.captcha = True
    await tenant.prepare()

    assert tenant.app.status is ApplicationStatus.NEEDS_HUMAN
    assert tenant.app.failure_reason == "hcaptcha challenge"
    # Nothing was typed or sent past it.
    assert tenant.ats.workday.created == []
    assert tenant.typed == [[]]


async def test_an_unknown_required_question_waits_for_a_person(tenant: Tenant) -> None:
    tenant.ats.workday.extra_question = True
    await tenant.prepare()

    assert tenant.app.status is ApplicationStatus.NEEDS_HUMAN
    fields, sheet = await tenant.form()
    series7 = fields["Do you hold an active Series 7 license?"]
    assert applying.missing_required(list(fields.values()), sheet) == [series7.key]
    # Workday wouldn't go past that page, so the later ones aren't known yet.
    assert "Gender" not in fields

    await edit_answers(tenant.db, tenant.app, [AnswerEdit(field_key=series7.key, value="No")])
    # A run that never gets as far as that page, as when CVS's own error page stopped one,
    # still keeps the answer for the run after it.
    tenant.ats.workday.went_wrong = 2
    await tenant.prepare()
    assert tenant.app.status is ApplicationStatus.NEEDS_HUMAN
    _, sheet = await tenant.form()
    assert sheet.answer_for(series7.key) is not None
    tenant.ats.workday.went_wrong = 0
    await tenant.prepare()
    # The answer given in review is kept for the next prepare, which gets to the end.
    assert tenant.app.status is ApplicationStatus.PENDING_REVIEW, tenant.app.failure_reason
    fields, sheet = await tenant.form()
    assert "Gender" in fields
    kept = sheet.answer_for(series7.key)
    assert kept is not None
    assert (kept.value, kept.source) == ("No", "human")

    # Once answered and saved, CVS-style dropdowns say "Yes Required"; the question is still read
    # from its legend on the run after.
    await tenant.prepare()
    assert tenant.app.status is ApplicationStatus.PENDING_REVIEW, tenant.app.failure_reason
    fields, _ = await tenant.form()
    assert "Are you legally authorized to work in the United States?" in fields
    assert "Yes" not in fields


async def test_answered_questions_are_read_by_their_legend(tenant: Tenant) -> None:
    await tenant.prepare()
    assert tenant.app.status is ApplicationStatus.PENDING_REVIEW, tenant.app.failure_reason
    # The draft now holds answers, so CVS draws each button with its saved value, the value's
    # id in the button's own value, and "No Required" for an aria-label.
    await tenant.prepare()
    assert tenant.app.status is ApplicationStatus.PENDING_REVIEW, tenant.app.failure_reason
    fields, _ = await tenant.form()
    questions = {label: f for label, f in fields.items() if f.section == "Application Questions"}
    for label in (
        "Are you legally authorized to work in the United States?",
        "Will you now or in the future require sponsorship for employment visa status?",
    ):
        assert label in questions, list(questions)
        assert questions[label].required is True, label
    assert not {"Yes", "No"} & fields.keys()


THANKS = "Thank you for your interest in Acme Robotics. Please review your application."


@pytest.mark.parametrize("note", ["", THANKS])
async def test_a_handed_off_wizard_is_filled_up_to_review(tenant: Tenant, note: str) -> None:
    tenant.ats.workday.extra_question = True
    # Thanks on the review page itself isn't the user having submitted.
    tenant.ats.workday.review_note = note
    await tenant.prepare()
    fields, _ = await tenant.form()
    series7 = fields["Do you hold an active Series 7 license?"].key
    await edit_answers(tenant.db, tenant.app, [AnswerEdit(field_key=series7, value="No")])
    assert tenant.app.status is ApplicationStatus.NEEDS_HUMAN

    revealed: list[str] = []

    async def reveal(page: Page) -> None:
        revealed.append(
            await page.locator("[data-automation-id=progressBarActiveStep]").inner_text()
        )

    handoff = asyncio.create_task(
        applying.hand_off(
            tenant.sessions,
            tenant.app.id,
            settings=tenant.settings,
            open_window=tenant.workspace,
            adapter_for=tenant.adapter_for,
            watch_s=60,
            poll_s=0.1,
            linger_s=0,
            reveal=reveal,
            verify_source=tenant.inbox,
        )
    )
    while not revealed:
        assert not handoff.done(), handoff
        await asyncio.sleep(0.1)
    # The answers reached the window only as far as the page that submits, which is left to
    # the user; Teky clicks nothing there.
    assert "Review" in revealed[0]
    assert tenant.ats.workday.submitted == []
    # Still watching for the user's click, whatever the page says.
    await asyncio.sleep(1)
    assert not handoff.done()
    await tenant.pages[-1].click("[data-automation-id=pageFooterNextButton]")

    assert await handoff is applying.HandoffOutcome.SUBMITTED
    [sent] = tenant.ats.workday.submitted
    assert sent["series7"] == "No"
    await tenant.db.refresh(tenant.app)
    assert tenant.app.status is ApplicationStatus.SUBMITTED


async def _reset_asked(tenant: Tenant, ago: timedelta) -> None:
    async with tenant.sessions() as session, session.begin():
        account = await get_or_create(session, tenant.store.cipher, "127.0.0.1", email=EMAIL)
        account.password_reset_at = datetime.now(UTC) - ago


async def _resets_told(tenant: Tenant) -> list[dict[str, Any]]:
    notes = await tenant.db.scalars(
        select(Notification).where(Notification.kind == NotificationKind.ATS_PASSWORD_RESET)
    )
    return [n.payload for n in notes]


async def test_a_refused_sign_in_goes_to_a_person(tenant: Tenant) -> None:
    async with tenant.sessions() as session, session.begin():
        await get_or_create(session, tenant.store.cipher, "127.0.0.1", email=EMAIL)
        await mark_used(session, "127.0.0.1")
    await _reset_asked(tenant, timedelta(hours=1))
    tenant.ats.workday.accounts[EMAIL] = {"password": "Someone-else's-1", "verified": True}
    await tenant.prepare()

    assert tenant.app.status is ApplicationStatus.NEEDS_HUMAN
    assert tenant.app.failure_reason == (
        f"{SIGN_IN_FAILED}: Wrong email address or password. Try again. {reset_recent('127.0.0.1')}"
    )
    assert tenant.ats.workday.created == []
    # Once a day at most, counted from what's stored.
    assert tenant.ats.workday.resets == []


@pytest.mark.parametrize("known", [True, False])
async def test_a_refused_sign_in_resets_the_password_once_and_signs_in(
    tenant: Tenant, known: bool
) -> None:
    """An account the user made at an employer themselves, with their own password.
    Teky asks for one reset, sets a password of its own from the emailed link, keeps it and
    signs in with it."""
    workday = tenant.ats.workday
    workday.quiet_exists = not known
    workday.accounts[EMAIL] = {"password": "His-own-old-1", "verified": True}
    if known:
        async with tenant.sessions() as session, session.begin():
            await get_or_create(session, tenant.store.cipher, "127.0.0.1", email=EMAIL)
            await mark_used(session, "127.0.0.1")
    before = datetime.now(UTC)
    await tenant.prepare()

    assert tenant.app.status is ApplicationStatus.PENDING_REVIEW, tenant.app.failure_reason
    assert workday.resets == [EMAIL]
    assert workday.created == []
    assert workday.sign_ins == [EMAIL]
    assert workday.submitted == []
    account = await _account(tenant)
    password = TokenCipher(tenant.settings).decrypt(account.encrypted_password)
    assert workday.accounts[EMAIL]["password"] == password != "His-own-old-1"
    assert account.password_reset_at is not None
    assert account.password_reset_at >= before
    assert account.reset_failed_at is None
    assert account.last_used_at is not None
    # Only mail sent after the request is read for its link.
    assert tenant.checked[-1][1] >= before
    assert await _resets_told(tenant) == [{"tenant": "127.0.0.1"}]

    # Signed in with the new password from then on; no second reset.
    await tenant.prepare()
    assert tenant.app.status is ApplicationStatus.PENDING_REVIEW, tenant.app.failure_reason
    assert workday.resets == [EMAIL]
    assert len(await _resets_told(tenant)) == 1


async def test_a_reset_a_day_old_may_be_asked_for_again(tenant: Tenant) -> None:
    async with tenant.sessions() as session, session.begin():
        await get_or_create(session, tenant.store.cipher, "127.0.0.1", email=EMAIL)
        await mark_used(session, "127.0.0.1")
    await _reset_asked(tenant, timedelta(hours=25))
    tenant.ats.workday.accounts[EMAIL] = {"password": "His-own-old-1", "verified": True}
    await tenant.prepare()

    assert tenant.app.status is ApplicationStatus.PENDING_REVIEW, tenant.app.failure_reason
    assert tenant.ats.workday.resets == [EMAIL]


@pytest.mark.parametrize("why", ["link refused", "still locked"])
async def test_a_reset_that_doesnt_get_it_signed_in_stops_until_marked_fixed(
    tenant: Tenant, why: str
) -> None:
    workday = tenant.ats.workday
    workday.accounts[EMAIL] = {"password": "His-own-old-1", "verified": True}
    async with tenant.sessions() as session, session.begin():
        await get_or_create(session, tenant.store.cipher, "127.0.0.1", email=EMAIL)
        await mark_used(session, "127.0.0.1")
    held = TokenCipher(tenant.settings).decrypt((await _account(tenant)).encrypted_password)
    workday.refuse_new_password = why == "link refused"
    workday.locked = why == "still locked"
    await tenant.prepare()

    assert tenant.app.status is ApplicationStatus.NEEDS_HUMAN
    reason = tenant.app.failure_reason or ""
    assert reason.startswith(f"{SIGN_IN_FAILED}: "), reason
    assert reset_failed("127.0.0.1", set_one=why == "still locked") in reason
    assert workday.resets == [EMAIL]
    account = await _account(tenant)
    assert account.reset_failed_at is not None
    assert workday.submitted == []
    # A new password the page turned down never replaces the one Teky had.
    kept = TokenCipher(tenant.settings).decrypt(account.encrypted_password)
    assert (kept == held) is (why == "link refused")
    assert len(await _resets_told(tenant)) == int(why == "still locked")

    # No more tries at all on that site, not even a sign-in, until he says it's fixed.
    tries = workday.sign_in_tries
    await tenant.prepare()
    assert tenant.app.status is ApplicationStatus.NEEDS_HUMAN
    assert tenant.app.failure_reason == f"{SIGN_IN_FAILED}: {reset_stopped('127.0.0.1')}"
    assert (workday.sign_in_tries, workday.resets) == (tries, [EMAIL])

    async with tenant.sessions() as session, session.begin():
        await mark_fixed(session, account.id)
    workday.locked = workday.refuse_new_password = False
    workday.accounts[EMAIL]["password"] = TokenCipher(tenant.settings).decrypt(
        account.encrypted_password
    )
    await tenant.prepare()
    assert tenant.app.status is ApplicationStatus.PENDING_REVIEW, tenant.app.failure_reason
    assert workday.resets == [EMAIL]


async def test_a_reset_email_that_doesnt_come_is_not_asked_for_twice(
    tenant: Tenant, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def nothing_yet(
        tenant_name: str, since: datetime, *, reset: bool = False, **_: object
    ) -> None:
        return None

    monkeypatch.setattr(tenant, "inbox", nothing_yet)
    workday = tenant.ats.workday
    workday.accounts[EMAIL] = {"password": "His-own-old-1", "verified": True}
    async with tenant.sessions() as session, session.begin():
        await get_or_create(session, tenant.store.cipher, "127.0.0.1", email=EMAIL)
        await mark_used(session, "127.0.0.1")
    await tenant.prepare()

    assert tenant.app.status is ApplicationStatus.NEEDS_HUMAN
    assert tenant.app.failure_reason == f"{SIGN_IN_FAILED}: {reset_waiting('127.0.0.1')}"
    assert workday.resets == [EMAIL]
    account = await _account(tenant)
    assert account.password_reset_at is not None
    assert account.reset_failed_at is None
    assert await _resets_told(tenant) == []

    await tenant.prepare()
    assert workday.resets == [EMAIL]


async def test_a_reset_workday_says_nothing_about_still_waits_for_its_email(
    tenant: Tenant,
) -> None:
    workday = tenant.ats.workday
    workday.forgot_silent = True
    workday.accounts[EMAIL] = {"password": "His-own-old-1", "verified": True}
    async with tenant.sessions() as session, session.begin():
        await get_or_create(session, tenant.store.cipher, "127.0.0.1", email=EMAIL)
        await mark_used(session, "127.0.0.1")
    await tenant.prepare()

    assert tenant.app.status is ApplicationStatus.PENDING_REVIEW, tenant.app.failure_reason
    assert workday.resets == [EMAIL]


async def test_a_refused_create_account_is_no_reason_to_reset(tenant: Tenant) -> None:
    """Only a sign-in Workday refused leads to a reset, not making an account."""
    workday = tenant.ats.workday
    workday.refuse_create = True
    await tenant.prepare()

    assert tenant.app.status is ApplicationStatus.NEEDS_HUMAN
    assert tenant.app.failure_reason == f"{SIGN_IN_FAILED}: {LOCKED_OUT}"
    assert workday.resets == []
    assert (await _account(tenant)).password_reset_at is None


async def test_a_captcha_on_the_forgot_password_form_is_left_to_a_person(
    tenant: Tenant,
) -> None:
    workday = tenant.ats.workday
    workday.forgot_captcha = True
    workday.accounts[EMAIL] = {"password": "His-own-old-1", "verified": True}
    async with tenant.sessions() as session, session.begin():
        await get_or_create(session, tenant.store.cipher, "127.0.0.1", email=EMAIL)
        await mark_used(session, "127.0.0.1")
    await tenant.prepare()

    assert tenant.app.status is ApplicationStatus.NEEDS_HUMAN
    assert "captcha" in (tenant.app.failure_reason or "").lower(), tenant.app.failure_reason
    assert workday.resets == []
    account = await _account(tenant)
    assert account.password_reset_at is None


@pytest.mark.parametrize("verify", [False, True])
async def test_a_new_account_sent_to_workdays_own_sign_in_page_signs_in_there(
    tenant: Tenant, verify: bool
) -> None:
    """CVS: making the account leads out of the application to the tenant's sign-in page, and
    signing in there to its home page; Teky signs in, goes back to the job and fills it."""
    workday = tenant.ats.workday
    workday.own_sign_in_page, workday.verify = True, verify
    await tenant.prepare()

    assert tenant.app.status is ApplicationStatus.PENDING_REVIEW, tenant.app.failure_reason
    assert workday.created == [EMAIL]
    assert workday.sign_ins == [EMAIL]
    assert len(tenant.checked) == int(verify)
    assert tenant.social_clicks == [False]
    fields, _ = await tenant.form()
    assert {f.key.split(" :: ")[0] for f in fields.values()} == {
        "My Information",
        "My Experience",
        "Application Questions",
        "Voluntary Disclosures",
    }
    assert workday.submitted == []


async def test_a_wrong_password_on_workdays_own_sign_in_page_goes_to_a_person(
    tenant: Tenant,
) -> None:
    tenant.ats.workday.own_sign_in_page = True
    tenant.ats.workday.verify = False
    tenant.ats.workday.accounts[EMAIL] = {"password": "Someone-else's-1", "verified": True}
    await _reset_asked(tenant, timedelta(hours=1))
    await tenant.prepare()

    assert tenant.app.status is ApplicationStatus.NEEDS_HUMAN
    assert tenant.app.failure_reason == (
        f"{SIGN_IN_FAILED}: Wrong email address or password. Try again. {ALREADY_THERE} "
        f"{reset_recent('127.0.0.1')}"
    )
    assert tenant.ats.workday.submitted == []


@pytest.mark.parametrize("own_page", [False, True])
async def test_an_account_already_there_with_another_password_goes_to_a_person(
    tenant: Tenant, own_page: bool
) -> None:
    """Making an account for an email that has one
    acts as if it worked and lands on a sign-in form, which then refuses Teky's password
    with only Workday's catch-all error."""
    workday = tenant.ats.workday
    workday.quiet_exists, workday.own_sign_in_page = True, own_page
    workday.accounts[EMAIL] = {"password": "Made-by-hand-1", "verified": True}
    await _reset_asked(tenant, timedelta(hours=1))
    await tenant.prepare()

    assert tenant.app.status is ApplicationStatus.NEEDS_HUMAN
    assert tenant.app.failure_reason == (
        f"{SIGN_IN_FAILED}: {LOCKED_OUT} {ALREADY_THERE} {reset_recent('127.0.0.1')}"
    )
    assert workday.created == []
    assert tenant.checked == []
    # Nothing marks Teky's password as one that works.
    [account] = (await tenant.db.scalars(select(AtsAccount))).all()
    await tenant.db.refresh(account)
    assert (account.verified_at, account.last_used_at) == (None, None)


async def test_an_account_already_there_with_teky_s_password_signs_in(tenant: Tenant) -> None:
    """The way out the hint gives: the account's password set to Teky's."""
    workday = tenant.ats.workday
    workday.quiet_exists = True
    async with tenant.sessions() as session, session.begin():
        account = await get_or_create(session, tenant.store.cipher, "127.0.0.1", email=EMAIL)
        password = tenant.store.cipher.decrypt(account.encrypted_password)
    workday.accounts[EMAIL] = {"password": password, "verified": True}
    await tenant.prepare()

    assert tenant.app.status is ApplicationStatus.PENDING_REVIEW, tenant.app.failure_reason
    assert (workday.created, workday.sign_ins) == ([], [EMAIL])
    [account] = (await tenant.db.scalars(select(AtsAccount))).all()
    await tenant.db.refresh(account)
    assert account.last_used_at is not None


async def test_a_job_already_applied_for_is_left_alone(tenant: Tenant) -> None:
    tenant.ats.workday.verify = False
    tenant.ats.workday.accounts[EMAIL] = {"password": "unused", "verified": True}
    tenant.ats.workday.submitted.append({"email": EMAIL})
    async with tenant.sessions() as session, session.begin():
        account = await get_or_create(session, tenant.store.cipher, "127.0.0.1", email=EMAIL)
        tenant.ats.workday.accounts[EMAIL]["password"] = tenant.store.cipher.decrypt(
            account.encrypted_password
        )
        await mark_used(session, "127.0.0.1")
    await tenant.prepare()

    assert tenant.app.status is ApplicationStatus.NEEDS_HUMAN
    assert tenant.app.failure_reason == ALREADY_APPLIED
