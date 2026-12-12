import asyncio
import uuid
from collections.abc import AsyncIterator, Collection, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from zoneinfo import ZoneInfo

import pytest
import structlog
from playwright.async_api import Page
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from structlog.testing import capture_logs

from teky.apply.adapters.base import (
    CAPTCHA_AFTER_SUBMIT,
    CODE_REQUESTED,
    EmailCheck,
    FieldFill,
    FillReport,
    SubmitResult,
)
from teky.apply.answers import DraftAnswer, DraftAnswers
from teky.apply.browser import (
    PRIVATE_REDIRECT,
    UNCHECKED_REDIRECT,
    PrivateRedirect,
    artifacts_for,
)
from teky.apply.form import FormField
from teky.apply.profile import load_profile
from teky.apply.sheet import Answer, AnswerSheet, Documents, FileRef
from teky.config import Settings
from teky.db.models import Application, Job, Notification
from teky.domain.applications import ApplicationStatus
from teky.domain.enums import ApplicationChannel, NotificationKind, ReviewKind, ReviewStatus
from teky.domain.state import InvalidTransition
from teky.llm.fake import FakeLLM
from teky.services import applying
from teky.services.applying import (
    DRY_RUN_REASON,
    AnswerEdit,
    AnswersLocked,
    InvalidAnswer,
    MailUnavailable,
    SubmitOutcome,
    WrongChannel,
    already_clicked,
    edit_answers,
    form_sheet,
    get_prepared,
    preparing,
    submit_application,
    submitting,
)
from teky.services.applying.filling import (
    SITE_REFUSED,
    SiteRefused,
    _as_taken,
    _taken,
    _with_kept_and_earlier,
)
from teky.services.copilot import send_to_chrome, take_back_from_chrome
from teky.services.workflow import resolve_review
from tests.factories import events_for, reviews_for
from tests.resume.canned import FIXTURES
from tests.services.form_fakes import (
    FORM_URL,
    ZONE,
    FakeAdapter,
    FakeBrowser,
    Harness,
    StubWindow,
    form,
    prefs,
    seed,
)

pytestmark = pytest.mark.db


async def test_prepare_fills_the_form_and_puts_it_up_for_review(harness: Harness) -> None:
    profile = load_profile(harness.settings.profile_path)
    app = await harness.application()

    prepared = await harness.prepare(app)

    assert prepared is not None
    assert app.status is ApplicationStatus.PENDING_REVIEW
    [review] = await reviews_for(harness.db, app.id, ReviewStatus.PENDING)
    assert review.kind is ReviewKind.APPLICATION
    assert harness.adapter.opened == [FORM_URL]
    assert harness.adapter.submits == 0
    # Uploaded under the applicant's name, not the stored file's hash.
    uploaded = (
        artifacts_for(harness.settings.artifacts_dir, app.id) / f"{profile.full_name} Resume.pdf"
    )
    assert harness.adapter.files[0].resume == uploaded
    assert uploaded.read_bytes() == harness.resume.read_bytes()

    stored = await harness.form(app)
    assert stored.adapter == "fake"
    assert stored.form_url == FORM_URL
    assert [f["key"] for f in stored.fields] == [f.key for f in form()]
    sheet = form_sheet(stored)
    answers = {a.field_key: a for a in sheet.answers}
    assert answers["#first_name"].value == profile.legal_name.first
    assert answers["#email"].value == profile.email
    assert answers["#authorized"].value == "Yes"
    assert answers["#resume"].value == FileRef(kind="resume", path=uploaded)
    # An optional question nothing answers stays blank rather than holding up review.
    assert [u.field_key for u in sheet.unanswered] == ["#heard"]
    assert stored.blockers == []
    assert {f["field_key"] for f in stored.fill_report} == set(answers)
    assert stored.screenshot_path == str(
        harness.browser.workspaces[0].artifacts / "01-prepared.png"
    )
    assert stored.resume_version_id == app.resume_version_id
    assert "form_prepared" in await harness.event_kinds(app)


async def test_a_required_question_nobody_can_answer_goes_to_a_human(harness: Harness) -> None:
    clearance = form()[0].model_copy(
        update={
            "key": "#clearance",
            "label": "Describe your security clearance",
            "kind": "textarea",
        }
    )
    harness.adapter.pages = [[*form(), clearance]]
    app = await harness.application()

    assert await harness.prepare(app) is None

    assert app.status is ApplicationStatus.NEEDS_HUMAN
    assert app.failure_reason is not None
    assert "Describe your security clearance" in app.failure_reason
    [review] = await reviews_for(harness.db, app.id, ReviewStatus.PENDING)
    assert review.kind is ReviewKind.NEEDS_HUMAN
    stored = await harness.form(app)
    assert [b["reason"] for b in stored.blockers] == ["required_unanswered"]
    assert stored.blockers[0]["field_key"] == "#clearance"
    # The rest is still filled in, so the person only has the one question left.
    assert len(harness.adapter.fills[0]) == 4


def _essay_form() -> list[FormField]:
    why = form()[0].model_copy(
        update={"key": "#why", "label": "Why do you want to work here?", "kind": "textarea"}
    )
    # Without #heard, the essay is the one question left for the model.
    return [*form()[:4], why]


def _essay_llm() -> FakeLLM:
    draft = DraftAnswer(
        field_key="#why", value="I build tools like yours.", confidence=0.9, rationale="resume"
    )
    return FakeLLM({"DraftAnswers": [DraftAnswers(answers=[draft])]})


@pytest.mark.parametrize("fill_essay_drafts", [False, True])
async def test_an_essay_draft_is_filled_for_review_only_when_asked(
    harness: Harness, tmp_path: Path, fill_essay_drafts: bool
) -> None:
    prefs_file = tmp_path / "preferences.yaml"
    prefs_file.write_text(
        harness.settings.preferences_path.read_text(encoding="utf-8")
        + f"\nfill_essay_drafts: {str(fill_essay_drafts).lower()}\n",
        encoding="utf-8",
    )
    harness.settings = harness.settings.model_copy(update={"preferences_path": prefs_file})
    harness.adapter.pages = [_essay_form()]
    app = await harness.application()

    await harness.prepare(app, llm=_essay_llm())

    stored = await harness.form(app)
    # Filled either way, and still below the bar so review flags it.
    [why] = [a for a in form_sheet(stored).answers if a.field_key == "#why"]
    assert why.value == "I build tools like yours."
    assert why.confidence < harness.settings.apply_min_confidence
    if fill_essay_drafts:
        assert app.status is ApplicationStatus.PENDING_REVIEW
        assert stored.blockers == []
    else:
        assert app.status is ApplicationStatus.NEEDS_HUMAN
        assert [(b["reason"], b["field_key"]) for b in stored.blockers] == [
            ("low_confidence", "#why")
        ]


async def test_unreadable_preferences_leave_essay_drafts_stopping(
    harness: Harness, tmp_path: Path
) -> None:
    harness.settings = harness.settings.model_copy(
        update={"preferences_path": tmp_path / "missing.yaml"}
    )
    harness.adapter.pages = [_essay_form()]
    app = await harness.application()

    await harness.prepare(app, llm=_essay_llm())

    assert app.status is ApplicationStatus.NEEDS_HUMAN
    stored = await harness.form(app)
    assert [(b["reason"], b["field_key"]) for b in stored.blockers] == [("low_confidence", "#why")]


def _prefs_with(harness: Harness, tmp_path: Path, line: str) -> None:
    prefs_file = tmp_path / "preferences.yaml"
    prefs_file.write_text(
        harness.settings.preferences_path.read_text(encoding="utf-8") + f"\n{line}\n",
        encoding="utf-8",
    )
    harness.settings = harness.settings.model_copy(update={"preferences_path": prefs_file})


@pytest.mark.parametrize("tick_terms_boxes", [False, True])
async def test_a_terms_box_is_ticked_only_when_asked(
    harness: Harness, tmp_path: Path, tick_terms_boxes: bool
) -> None:
    _prefs_with(harness, tmp_path, f"tick_terms_boxes: {str(tick_terms_boxes).lower()}")
    label = "I accept the terms and conditions"
    terms = FormField(key="#terms", label=label, kind="checkbox", options=[label], required=True)
    harness.adapter.pages = [[*form(), terms]]
    app = await harness.application()

    await harness.prepare(app)

    stored = await harness.form(app)
    ticked = [a for a in form_sheet(stored).answers if a.field_key == "#terms"]
    if tick_terms_boxes:
        assert [(a.value, a.source) for a in ticked] == [([label], "default")]
        assert stored.blockers == []
    else:
        assert ticked == []
        assert app.status is ApplicationStatus.NEEDS_HUMAN
        assert [(b["reason"], b["field_key"]) for b in stored.blockers] == [
            ("required_unanswered", "#terms")
        ]


async def test_unreadable_preferences_leave_terms_boxes_stopping(
    harness: Harness, tmp_path: Path
) -> None:
    harness.settings = harness.settings.model_copy(
        update={"preferences_path": tmp_path / "missing.yaml"}
    )
    label = "I accept the terms and conditions"
    terms = FormField(key="#terms", label=label, kind="checkbox", options=[label], required=True)
    harness.adapter.pages = [[*form(), terms]]
    app = await harness.application()

    await harness.prepare(app)

    assert app.status is ApplicationStatus.NEEDS_HUMAN
    stored = await harness.form(app)
    assert [(b["reason"], b["field_key"]) for b in stored.blockers] == [
        ("required_unanswered", "#terms")
    ]


async def test_a_captcha_stops_preparing_before_anything_is_filled(harness: Harness) -> None:
    harness.adapter.blockers = ["recaptcha challenge"]
    app = await harness.application()

    assert await harness.prepare(app) is None

    assert app.status is ApplicationStatus.NEEDS_HUMAN
    assert app.failure_reason == "recaptcha challenge"
    assert harness.adapter.fills == []
    stored = await harness.form(app)
    assert stored.blockers == [
        {"reason": "page", "detail": "recaptcha challenge", "field_key": None}
    ]
    assert stored.screenshot_path is not None


async def test_a_value_the_page_wont_take_goes_to_a_human(harness: Harness) -> None:
    harness.adapter.wrong = [{"#authorized"}]
    app = await harness.application()

    assert await harness.prepare(app) is None

    assert app.status is ApplicationStatus.NEEDS_HUMAN
    stored = await harness.form(app)
    assert [(b["reason"], b["field_key"]) for b in stored.blockers] == [
        ("fill_mismatch", "#authorized")
    ]


async def test_a_crash_while_preparing_needs_a_human_and_drops_the_old_form(
    harness: Harness,
) -> None:
    app = await harness.application()
    await harness.prepare(app)
    harness.adapter.fail_open = RuntimeError("net::ERR_CONNECTION_RESET")

    assert await harness.prepare(app) is None

    assert app.status is ApplicationStatus.NEEDS_HUMAN
    assert app.failure_reason == (
        "preparing the form failed: RuntimeError: net::ERR_CONNECTION_RESET"
    )
    assert await get_prepared(harness.db, app.id) is None
    assert "prepare_failed" in await harness.event_kinds(app)


async def test_a_crash_while_preparing_keeps_what_a_person_answered(harness: Harness) -> None:
    """A run that timed out once took the pay a person had picked with it."""
    app = await harness.application()
    await harness.prepare(app)
    await edit_answers(harness.db, app, [AnswerEdit(field_key="#heard", value="Referral")])
    harness.adapter.fail_open = RuntimeError("net::ERR_CONNECTION_RESET")

    assert await harness.prepare(app) is None

    stored = await harness.form(app)
    assert [(a["field_key"], a["value"]) for a in stored.answers] == [("#heard", "Referral")]
    # Nothing on it was filled in this time, so it can't be what an approval sends.
    assert [b["reason"] for b in stored.blockers] == ["page"]
    harness.adapter.fail_open = None
    await harness.prepare(app)
    refilled = {a.field_key: a for a in harness.adapter.fills[-1]}
    assert (refilled["#heard"].value, refilled["#heard"].source) == ("Referral", "human")


async def test_preparing_again_replaces_the_form_in_review(harness: Harness) -> None:
    app = await harness.application()
    first = await harness.prepare(app)
    [old_review] = await reviews_for(harness.db, app.id, ReviewStatus.PENDING)

    second = await harness.prepare(app)

    assert first is not None
    assert second is not None
    assert second.id == first.id
    assert app.status is ApplicationStatus.PENDING_REVIEW
    [review] = await reviews_for(harness.db, app.id, ReviewStatus.PENDING)
    assert review.id != old_review.id


SOURCE_MENU = FormField(
    key="#source",
    label="How did you hear about us?",
    kind="combobox",
    options=["Referral", "LinkedIn", "Job Fair"],
)


def covered_source(pick: str) -> FormField:
    # As a Workday draft draws an earlier run's pick: over the search box, hiding the menu.
    return SOURCE_MENU.model_copy(update={"options": [], "current_value": [pick]})


async def source_result(harness: Harness, app: Application) -> Answer | str:
    sheet = form_sheet(await harness.form(app))
    if (answer := sheet.answer_for("#source")) is not None:
        return answer
    [left] = [u.reason for u in sheet.unanswered if u.field_key == "#source"]
    return left


async def test_preparing_again_keeps_the_source_pick_teky_made_under_it(harness: Harness) -> None:
    harness.adapter.pages = [[SOURCE_MENU], [covered_source("LinkedIn")]]
    app = await harness.application()
    await harness.prepare(app)
    first = await source_result(harness, app)
    assert isinstance(first, Answer)
    assert (first.value, first.source) == ("LinkedIn", "default")

    # The third prepare checks the second's answer, made over a menu it couldn't read.
    for _ in range(2):
        await harness.prepare(app)
        again = await source_result(harness, app)
        assert isinstance(again, Answer)
        assert (again.value, again.source) == ("LinkedIn", "default")
        assert harness.adapter.fills[-1] == [again]
        # Review offers no menu the page didn't show.
        [stored] = (await harness.form(app)).fields
        assert (stored["options"], stored["menu_before"]) == ([], SOURCE_MENU.options)


async def test_his_answer_over_a_kept_source_pick_stays_on_preparing_again(
    harness: Harness,
) -> None:
    harness.adapter.pages = [[SOURCE_MENU], [covered_source("LinkedIn")]]
    app = await harness.application()
    await harness.prepare(app)
    await harness.prepare(app)
    await edit_answers(harness.db, app, [AnswerEdit(field_key="#source", value="Referral")])

    await harness.prepare(app)

    mine = await source_result(harness, app)
    assert isinstance(mine, Answer)
    assert (mine.value, mine.source) == ("Referral", "human")


async def test_preparing_again_leaves_a_source_pick_teky_did_not_make_to_check(
    harness: Harness,
) -> None:
    harness.adapter.pages = [[SOURCE_MENU], [covered_source("Referral")]]
    harness.adapter.menus = {"#source": SOURCE_MENU}
    app = await harness.application()
    await harness.prepare(app)
    await harness.prepare(app)

    left = await source_result(harness, app)
    assert left == "Referral is already chosen on the form; check it"
    # His saved answer is never typed over the pick.
    assert harness.adapter.fills[-1] == []
    # A person may have chosen it after Teky's own pick, so it stays on.
    assert harness.adapter.uncovered == []

    # The second form saved no answer under the pick, which still stays on the next time.
    await harness.prepare(app)

    assert harness.adapter.uncovered == []
    assert await source_result(harness, app) == "Referral is already chosen on the form; check it"


async def test_a_failed_prepare_never_lets_teky_take_off_a_pill_a_person_may_have_chosen(
    harness: Harness,
) -> None:
    harness.adapter.pages = [[SOURCE_MENU], [covered_source("Referral")]]
    harness.adapter.menus = {"#source": SOURCE_MENU}
    app = await harness.application()
    await harness.prepare(app)
    await harness.prepare(app)
    assert await source_result(harness, app) == "Referral is already chosen on the form; check it"

    # A failed prepare drops the stored form, but the form was still shown to a person once.
    harness.adapter.fail_open = RuntimeError("net::ERR_CONNECTION_RESET")
    assert await harness.prepare(app) is None
    harness.adapter.fail_open = None
    await harness.prepare(app)

    assert harness.adapter.uncovered == []
    assert await source_result(harness, app) == "Referral is already chosen on the form; check it"


async def test_a_prepare_that_crashed_after_reading_the_form_leaves_a_later_pill_to_check(
    harness: Harness,
) -> None:
    harness.adapter.pages = [[SOURCE_MENU], [covered_source("Referral")]]
    harness.adapter.menus = {"#source": SOURCE_MENU}
    harness.adapter.fail_fill = RuntimeError("boom")
    app = await harness.application()
    assert await harness.prepare(app) is None
    # A person may have chosen on the page it showed before the crash.
    harness.adapter.fail_fill = None

    await harness.prepare(app)

    assert harness.adapter.uncovered == []
    assert await source_result(harness, app) == "Referral is already chosen on the form; check it"


async def test_a_prepare_that_crashed_reading_the_form_still_leaves_a_later_pill_to_check(
    harness: Harness,
) -> None:
    harness.adapter.pages = [[covered_source("Referral")]]
    harness.adapter.menus = {"#source": SOURCE_MENU}
    harness.adapter.fail_fields = RuntimeError("boom")
    app = await harness.application()
    assert await harness.prepare(app) is None
    # The form had loaded, so a person may have chosen on it before the crash.
    harness.adapter.fail_fields = None

    await harness.prepare(app)

    assert harness.adapter.uncovered == []
    assert await source_result(harness, app) == "Referral is already chosen on the form; check it"


async def test_a_cancelled_prepare_after_reading_the_form_leaves_a_later_pill_to_check(
    harness: Harness,
) -> None:
    harness.adapter.pages = [[SOURCE_MENU], [covered_source("Referral")]]
    harness.adapter.menus = {"#source": SOURCE_MENU}
    # Not an Exception, so the prepare's own handler never sees it.
    harness.adapter.fail_fill = asyncio.CancelledError()  # type: ignore[assignment]
    app = await harness.application()
    with pytest.raises(asyncio.CancelledError):
        await harness.prepare(app)
    harness.adapter.fail_fill = None

    await harness.prepare(app)

    assert harness.adapter.uncovered == []
    assert await source_result(harness, app) == "Referral is already chosen on the form; check it"


async def test_a_source_pill_is_retaken_when_only_failed_prepares_came_before(
    harness: Harness,
) -> None:
    harness.adapter.pages = [[covered_source("Referral")]]
    harness.adapter.menus = {"#source": SOURCE_MENU}
    harness.adapter.fail_open = RuntimeError("net::ERR_CONNECTION_RESET")
    app = await harness.application()
    await harness.prepare(app)
    harness.adapter.fail_open = None

    await harness.prepare(app)

    assert harness.adapter.uncovered == ["#source"]
    again = await source_result(harness, app)
    assert isinstance(again, Answer)
    assert again.source == "default"
    assert "showed 'Referral'; Teky took it off" in again.rationale


async def test_preparing_again_retakes_a_source_pill_no_earlier_answer_vouches_for(
    harness: Harness,
) -> None:
    harness.adapter.pages = [[covered_source("Referral")]]
    harness.adapter.menus = {"#source": SOURCE_MENU}
    app = await harness.application()

    await harness.prepare(app)

    again = await source_result(harness, app)
    assert isinstance(again, Answer)
    assert again.source == "default"
    assert again.value in SOURCE_MENU.options
    assert [a.value for a in harness.adapter.fills[-1]] == [again.value]
    assert "showed 'Referral'; Teky took it off and picked" in again.rationale
    # Review offers the menu that was read once the pick came off.
    [stored] = (await harness.form(app)).fields
    assert stored["options"] == SOURCE_MENU.options


async def test_a_source_pill_he_asks_to_answer_each_time_is_not_taken_off(
    harness: Harness, tmp_path: Path
) -> None:
    profile = tmp_path / "profile.yaml"
    profile.write_text((FIXTURES / "profile.yaml").read_text() + "\nask_each_time: [how_found]\n")
    harness.adapter.pages = [[covered_source("Referral")]]
    harness.adapter.menus = {"#source": SOURCE_MENU}
    app = await harness.application()

    await harness.prepare(app, profile_path=profile)

    assert harness.adapter.uncovered == []
    assert await source_result(harness, app) == "you asked to answer this yourself each time"


async def test_a_source_pill_is_retaken_without_a_model_call(harness: Harness) -> None:
    # None of these rows is one the source rule takes, so only a model could pick.
    harness.adapter.pages = [[covered_source("Referral")]]
    harness.adapter.menus = {
        "#source": SOURCE_MENU.model_copy(update={"options": ["Agency", "Other"]})
    }
    app = await harness.application()
    llm = FakeLLM()

    await harness.prepare(app, llm=llm)

    assert harness.adapter.uncovered == ["#source"]
    assert llm.calls == []
    # The pick is off the live form now, which review has to say: a person may have made it.
    assert await source_result(harness, app) == (
        "Fake showed 'Referral'; Teky took it off to read the menu, and no rule or saved answer "
        "fits"
    )


async def test_a_source_pill_taken_off_is_named_where_the_menu_walk_goes_deeper(
    harness: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    top = ["Agency", "Employee Referral", "Job Board/Social Media Web Site", "Other"]
    harness.adapter.pages = [[covered_source("Employee Referral")]]
    harness.adapter.menus = {"#source": SOURCE_MENU.model_copy(update={"options": top})}
    fill = harness.adapter.fill

    async def walked(page: Page, answers: Sequence[Answer], *args: Any, **kw: Any) -> FillReport:
        report = await fill(page, answers, *args, **kw)
        deeper = [
            f.model_copy(update={"expected": f"{f.expected} > LinkedIn"})
            if f.field_key == "#source"
            else f
            for f in report.fields
        ]
        return report.model_copy(update={"fields": deeper})

    monkeypatch.setattr(harness.adapter, "fill", walked)
    app = await harness.application()

    await harness.prepare(app)

    again = await source_result(harness, app)
    assert isinstance(again, Answer)
    assert again.value == "Job Board/Social Media Web Site > LinkedIn"
    assert "showed 'Employee Referral'; Teky took it off" in again.rationale
    assert "opens more choices here" in again.rationale


async def test_a_source_pill_is_not_taken_off_where_he_answered_it_before(
    harness: Harness,
) -> None:
    harness.adapter.pages = [[SOURCE_MENU], [covered_source("LinkedIn")]]
    harness.adapter.menus = {"#source": SOURCE_MENU}
    app = await harness.application()
    await harness.prepare(app)
    await edit_answers(harness.db, app, [AnswerEdit(field_key="#source", value="Referral")])

    await harness.prepare(app)

    assert harness.adapter.uncovered == []
    # His answer was asked over a menu the pick now hides, so it isn't the same question.
    assert await source_result(harness, app) == "LinkedIn is already chosen on the form; check it"

    await harness.prepare(app)

    assert harness.adapter.uncovered == []


async def test_copilot_applications_are_never_prepared(harness: Harness) -> None:
    app = await seed(harness.db, harness.resume, channel=ApplicationChannel.COPILOT)

    with pytest.raises(WrongChannel):
        await harness.prepare(app)
    assert harness.adapter.opened == []


async def test_prepare_refuses_adzuna_only_job(harness: Harness) -> None:
    app = await harness.application()
    job = await harness.db.get_one(Job, app.job_id)
    job.apply_url = "https://www.adzuna.com/land/ad/4851235501?se=abc&v=1"
    await harness.db.flush()

    assert await harness.prepare(app) is None

    assert app.status is ApplicationStatus.NEEDS_HUMAN
    assert app.failure_reason == "No company application link yet"
    # The browser never opened Adzuna's link.
    assert harness.adapter.opened == []
    assert harness.browser.workspaces == []


def working_at(harness: Harness, org: str, end: str = "Present") -> None:
    job = harness.master.experience[0].model_copy(
        update={"org": org, "start": "Jan 2024", "end": end}
    )
    harness.master = harness.master.model_copy(update={"experience": [job]})


async def test_a_job_at_his_current_employer_is_never_prepared(harness: Harness) -> None:
    working_at(harness, "Acme, Inc.")
    app = await harness.application()

    assert await harness.prepare(app) is None

    assert app.status is ApplicationStatus.NEEDS_HUMAN
    assert app.failure_reason == (
        "This is your current employer (Acme): apply through its internal careers site"
    )
    assert harness.adapter.opened == []
    assert harness.browser.workspaces == []


async def test_a_reviewed_form_is_dropped_once_the_job_is_at_his_current_employer(
    harness: Harness,
) -> None:
    app = await harness.application()
    await harness.prepare(app)
    assert app.status is ApplicationStatus.PENDING_REVIEW
    working_at(harness, "Acme")

    assert await harness.prepare(app) is None

    assert app.status is ApplicationStatus.NEEDS_HUMAN
    # Left behind, the old form could still be approved and submitted.
    assert await get_prepared(harness.db, app.id) is None


async def test_a_chrome_only_job_at_his_current_employer_skips_the_copilot(
    harness: Harness,
) -> None:
    working_at(harness, "Acme")
    app = await harness.application()
    job = await harness.db.get_one(Job, app.job_id)
    job.apply_url = "https://jobs.smartrecruiters.com/Acme/744000099887766"
    await harness.db.flush()

    assert await harness.prepare(app) is None

    assert app.status is ApplicationStatus.NEEDS_HUMAN
    assert app.channel is ApplicationChannel.ATS
    assert app.failure_reason is not None
    assert app.failure_reason.startswith("This is your current employer (Acme)")


@pytest.mark.parametrize(
    ("org", "end"), [("Acme", "Jun 2024"), ("Acme Robotics", "Present"), ("Acm", "Present")]
)
async def test_a_past_employer_or_a_near_name_is_prepared(
    harness: Harness, org: str, end: str
) -> None:
    working_at(harness, org, end)
    app = await harness.application()

    await harness.prepare(app)

    assert app.status is ApplicationStatus.PENDING_REVIEW


async def test_with_no_master_resume_a_job_is_prepared(harness: Harness) -> None:
    harness.master = None  # type: ignore[assignment]
    app = await harness.application()

    await harness.prepare(app)

    assert app.status is ApplicationStatus.PENDING_REVIEW


async def test_only_a_tailored_or_reviewed_application_is_prepared(harness: Harness) -> None:
    app = await harness.application(ApplicationStatus.APPROVED)

    with pytest.raises(InvalidTransition):
        await harness.prepare(app)


async def test_a_decision_made_while_preparing_wins(harness: Harness) -> None:
    app = await harness.application()
    original = harness.adapter.fields

    async def rejected_meanwhile(page: Any) -> Any:
        async with harness.sessions() as session, session.begin():
            other = await session.get_one(Application, app.id)
            other.status = ApplicationStatus.REJECTED
        return await original(page)

    harness.adapter.fields = rejected_meanwhile  # type: ignore[method-assign]

    assert await harness.prepare(app) is None
    assert app.status is ApplicationStatus.REJECTED
    assert await get_prepared(harness.db, app.id) is None
    assert "prepare_discarded" in await harness.event_kinds(app)


async def test_a_dry_run_stops_short_of_the_submit_button(harness: Harness) -> None:
    app = await harness.ready()

    assert await harness.submit(app) is SubmitOutcome.DRY_RUN

    assert harness.adapter.submits == 0
    assert app.status is ApplicationStatus.NEEDS_HUMAN
    assert app.failure_reason == DRY_RUN_REASON
    assert app.applied_at is None
    assert app.submitted_at is None
    # Refilled from what was stored, on a fresh visit.
    assert len(harness.adapter.fills) == 2
    assert harness.adapter.fills[1] == harness.adapter.fills[0]
    stored = await harness.form(app)
    assert stored.final_screenshot_path is not None
    assert stored.final_screenshot_path.endswith("dry-run.png")
    assert "dry_run" in await harness.event_kinds(app)
    moves = [
        (e.payload["from"], e.payload["to"])
        for e in await events_for(harness.db, app.id)
        if e.kind == "status_changed"
    ][-2:]
    assert moves == [("approved", "submitting"), ("submitting", "needs_human")]


async def test_an_approval_to_submit_for_real_gets_past_dry_run(harness: Harness) -> None:
    app = await harness.ready()
    app.submit_live = True
    await harness.db.flush()

    assert await harness.submit(app, apply_dry_run=True) is SubmitOutcome.SUBMITTED
    assert harness.adapter.submits == 1


async def test_a_demo_never_submits_even_when_approved_for_real(harness: Harness) -> None:
    app = await harness.ready()
    app.submit_live = True
    await harness.db.flush()

    assert await harness.submit(app, demo=True) is SubmitOutcome.DRY_RUN
    assert harness.adapter.submits == 0


async def test_a_real_submit_uses_the_edited_answers_and_records_the_confirmation(
    harness: Harness,
) -> None:
    app = await harness.application()
    await harness.prepare(app)
    await edit_answers(harness.db, app, [AnswerEdit(field_key="#heard", value="Referral")])
    await harness.approve(app)

    assert await harness.submit(app, apply_dry_run=False) is SubmitOutcome.SUBMITTED

    assert harness.adapter.submits == 1
    assert app.status is ApplicationStatus.SUBMITTED
    assert app.submitted_at is not None
    assert app.applied_at is not None
    assert app.applied_at <= app.submitted_at
    refilled = {a.field_key: a for a in harness.adapter.fills[-1]}
    assert refilled["#heard"].value == "Referral"
    assert refilled["#heard"].source == "human"
    stored = await harness.form(app)
    assert stored.confirmation_text == "Thanks for applying!"
    assert stored.final_screenshot_path is not None
    [submitted] = [e for e in await events_for(harness.db, app.id) if e.kind == "submitted"]
    assert submitted.payload["url"] == FORM_URL + "/thanks"


PLATFORM = FormField(
    key="#platform", label="Which social media platform?", kind="select", options=["Instagram"]
)


@dataclass
class GrowingAdapter(FakeAdapter):
    """A one-page form, like Eightfold's, that asks which platform once "Social media" is
    picked for how you heard about the job."""

    revealed: bool = False

    async def open(self, page: Page, url: str) -> None:
        await super().open(page, url)
        self.revealed = False

    async def fields(self, page: Page) -> list[FormField]:
        heard = form()[-1].model_copy(update={"options": ["Referral", "Social media"]})
        return [*form()[:-1], heard, *([PLATFORM] if self.revealed else [])]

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
        keys = {f.key for f in fields or []}
        report = await super().fill(
            page, [a for a in answers if a.field_key in keys], files, fields=fields, exact=exact
        )
        if any(a.field_key == "#heard" and a.value == "Social media" for a in answers):
            self.revealed = True
        missing = [
            FieldFill(
                field_key=a.field_key,
                label=a.field_key,
                expected=str(a.value),
                error="the field isn't on the page",
            )
            for a in answers
            if a.field_key not in keys
        ]
        return FillReport(fields=[*report.fields, *missing])


async def test_a_question_an_answer_brings_up_on_a_one_page_form_is_filled_too(
    harness: Harness,
) -> None:
    harness.browser.adapter = GrowingAdapter()
    app = await harness.application()
    await harness.prepare(app)
    await edit_answers(harness.db, app, [AnswerEdit(field_key="#heard", value="Social media")])

    await harness.prepare(app)

    assert PLATFORM.key in [f["key"] for f in (await harness.form(app)).fields]
    await edit_answers(harness.db, app, [AnswerEdit(field_key="#platform", value="Instagram")])
    await harness.approve(app)

    assert await harness.submit(app, apply_dry_run=False) is SubmitOutcome.SUBMITTED
    refilled = [a.field_key for fill in harness.adapter.fills[-2:] for a in fill]
    assert refilled.count("#platform") == 1


async def test_an_answer_whose_question_never_comes_up_on_a_one_page_form_is_reported(
    harness: Harness,
) -> None:
    harness.browser.adapter = GrowingAdapter()
    app = await harness.application()
    await harness.prepare(app)
    await edit_answers(harness.db, app, [AnswerEdit(field_key="#heard", value="Social media")])
    await harness.prepare(app)
    await edit_answers(
        harness.db,
        app,
        [
            AnswerEdit(field_key="#heard", value="Referral"),
            AnswerEdit(field_key="#platform", value="Instagram"),
        ],
    )
    await harness.approve(app)

    assert await harness.submit(app, apply_dry_run=False) is SubmitOutcome.NEEDS_HUMAN
    assert harness.adapter.submits == 0
    assert app.failure_reason == "#platform: couldn't be filled in"


async def test_a_mismatch_on_refill_goes_to_a_human_without_submitting(
    harness: Harness,
) -> None:
    app = await harness.ready()
    harness.adapter.wrong = [{"#email"}]

    assert await harness.submit(app, apply_dry_run=False) is SubmitOutcome.NEEDS_HUMAN

    assert harness.adapter.submits == 0
    assert app.status is ApplicationStatus.NEEDS_HUMAN
    assert app.failure_reason is not None
    assert "#email" in app.failure_reason
    assert app.applied_at is None
    assert "refill_mismatch" in await harness.event_kinds(app)


async def test_a_new_field_on_refill_goes_to_a_human(harness: Harness) -> None:
    extra = FormField(key="#pronouns", label="Pronouns", kind="text")
    harness.adapter.pages = [form(), [*form(), extra]]
    app = await harness.ready()

    assert await harness.submit(app, apply_dry_run=False) is SubmitOutcome.NEEDS_HUMAN

    assert harness.adapter.submits == 0
    assert app.failure_reason == "Pronouns: a new field since the form was prepared"


async def test_a_new_optional_opt_in_left_unticked_does_not_stop_the_submit(
    harness: Harness,
) -> None:
    extra = FormField(
        key="#save-answers", label="Save my answers for future applications", kind="checkbox"
    )
    harness.adapter.pages = [form(), [*form(), extra]]
    app = await harness.ready()

    assert await harness.submit(app, apply_dry_run=False) is SubmitOutcome.SUBMITTED

    assert harness.adapter.submits == 1
    assert "#save-answers" not in {a.field_key for a in harness.adapter.fills[-1]}


@pytest.mark.parametrize(
    "extra",
    [
        FormField(key="#consent", label="I agree to the terms", kind="checkbox", required=True),
        FormField(
            key="#newsletter",
            label="Send me job alerts",
            kind="checkbox",
            options=["Send me job alerts"],
            current_value=["Send me job alerts"],
        ),
    ],
)
async def test_a_new_choice_that_is_required_or_already_picked_goes_to_a_human(
    harness: Harness, extra: FormField
) -> None:
    harness.adapter.pages = [form(), [*form(), extra]]
    app = await harness.ready()

    assert await harness.submit(app, apply_dry_run=False) is SubmitOutcome.NEEDS_HUMAN

    assert harness.adapter.submits == 0
    assert app.failure_reason == f"{extra.label}: a new field since the form was prepared"


async def test_a_question_that_changed_under_its_key_goes_to_a_human(harness: Harness) -> None:
    # Keys can come from position, so swapped questions keep each other's keys.
    changed = [
        f.model_copy(update={"label": "Will you require sponsorship?"})
        if f.key == "#authorized"
        else f
        for f in form()
    ]
    harness.adapter.pages = [form(), changed]
    app = await harness.ready()

    assert await harness.submit(app, apply_dry_run=False) is SubmitOutcome.NEEDS_HUMAN

    assert harness.adapter.submits == 0
    assert app.failure_reason == (
        "Will you require sponsorship?: the question changed since the form was reviewed"
    )


async def test_new_options_under_a_reviewed_question_go_to_a_human(harness: Harness) -> None:
    changed = [
        f.model_copy(update={"options": ["Yes", "No", "Yes, with sponsorship"]})
        if f.key == "#authorized"
        else f
        for f in form()
    ]
    harness.adapter.pages = [form(), changed]
    app = await harness.ready()

    assert await harness.submit(app, apply_dry_run=False) is SubmitOutcome.NEEDS_HUMAN
    assert harness.adapter.submits == 0


async def test_a_refill_only_takes_the_reviewed_options_word_for_word(harness: Harness) -> None:
    app = await harness.ready()

    await harness.submit(app)

    assert harness.adapter.exact == [False, True]


async def test_a_form_prepared_behind_a_blocker_is_never_submitted(harness: Harness) -> None:
    harness.adapter.blockers = ["recaptcha challenge"]
    app = await harness.application()
    await harness.prepare(app)
    assert app.status is ApplicationStatus.NEEDS_HUMAN
    await harness.approve(app, ReviewKind.NEEDS_HUMAN)
    # The wall is gone on the next visit, and nothing on the page is marked required.
    harness.adapter.blockers = []
    harness.adapter.pages = [[f.model_copy(update={"required": False}) for f in form()]]

    assert await harness.submit(app, apply_dry_run=False) is SubmitOutcome.NEEDS_HUMAN

    assert harness.adapter.submits == 0
    assert harness.adapter.fills == []
    assert app.failure_reason is not None
    assert "prepare it again" in app.failure_reason


async def test_a_page_with_no_form_goes_to_a_human(harness: Harness) -> None:
    harness.adapter.pages = [[]]
    app = await harness.application()

    assert await harness.prepare(app) is None

    assert app.status is ApplicationStatus.NEEDS_HUMAN
    assert app.failure_reason == "found no form to fill in"


async def test_a_blocker_that_shows_up_after_filling_stops_prepare(harness: Harness) -> None:
    harness.adapter.blockers_after_fill = ["hcaptcha challenge"]
    app = await harness.application()

    assert await harness.prepare(app) is None

    assert app.status is ApplicationStatus.NEEDS_HUMAN
    assert app.failure_reason == "hcaptcha challenge"


async def test_a_blocker_that_shows_up_after_refilling_stops_the_click(harness: Harness) -> None:
    app = await harness.ready()
    harness.adapter.blockers_after_fill = ["hcaptcha challenge"]

    assert await harness.submit(app, apply_dry_run=False) is SubmitOutcome.NEEDS_HUMAN

    assert harness.adapter.submits == 0
    assert app.failure_reason == "hcaptcha challenge"
    assert app.applied_at is None


async def test_failure_reasons_name_the_field_not_the_answer(harness: Harness) -> None:
    app = await harness.ready()
    harness.adapter.wrong = [{"#email"}]

    await harness.submit(app, apply_dry_run=False)

    assert app.failure_reason == "#email: the page shows a different value"
    assert "jordan" not in str(await harness.event_kinds(app))


async def test_an_emailed_code_is_typed_in_and_the_form_resubmitted(harness: Harness) -> None:
    harness.adapter.result = SubmitResult(confirmed=False, url=FORM_URL, blocker=CODE_REQUESTED)
    harness.adapter.after_code_result = SubmitResult(
        confirmed=True, confirmation_text="Thank you for applying!", url=FORM_URL
    )
    asked: list[str] = []

    async def code_source(company: str, since: datetime) -> str | None:
        asked.append(company)
        return "gukTkqh1"

    app = await harness.ready()
    outcome = await harness.submit(app, apply_dry_run=False, code_source=code_source)

    assert outcome is SubmitOutcome.SUBMITTED
    assert asked == ["Acme"]
    assert harness.adapter.codes == ["gukTkqh1"]
    assert harness.adapter.submits == 2


async def test_a_code_that_never_comes_leaves_it_to_try_again(harness: Harness) -> None:
    harness.adapter.result = SubmitResult(confirmed=False, url=FORM_URL, blocker=CODE_REQUESTED)

    async def no_code(company: str, since: datetime) -> str | None:
        return None

    app = await harness.ready()
    outcome = await harness.submit(app, apply_dry_run=False, code_source=no_code)

    assert outcome is SubmitOutcome.NEEDS_HUMAN
    assert app.failure_reason is not None
    assert "security code" in app.failure_reason
    assert "finish it yourself" in app.failure_reason
    assert "window" not in app.failure_reason
    # The ATS holds an application without its code, so nothing went in.
    assert app.applied_at is None
    assert harness.adapter.codes == []


async def test_a_code_gmail_couldnt_be_read_for_says_why(harness: Harness) -> None:
    harness.adapter.result = SubmitResult(confirmed=False, url=FORM_URL, blocker=CODE_REQUESTED)

    async def lapsed(company: str, since: datetime) -> str | None:
        raise MailUnavailable("Gmail access lapsed")

    app = await harness.ready()
    outcome = await harness.submit(app, apply_dry_run=False, code_source=lapsed)

    assert outcome is SubmitOutcome.NEEDS_HUMAN
    assert app.failure_reason is not None
    assert "Gmail access lapsed, so Teky couldn't read it" in app.failure_reason
    assert "reconnect Gmail in Settings, then finish it yourself" in app.failure_reason
    assert app.applied_at is None


async def test_a_gmail_problem_reconnecting_wont_fix_isnt_blamed_on_access(
    harness: Harness,
) -> None:
    harness.adapter.result = SubmitResult(confirmed=False, url=FORM_URL, blocker=CODE_REQUESTED)

    async def broken(company: str, since: datetime) -> str | None:
        raise MailUnavailable("Teky couldn't open Gmail (see the worker log)", reconnect=False)

    app = await harness.ready()
    await harness.submit(app, apply_dry_run=False, code_source=broken)

    assert app.failure_reason is not None
    assert "but Teky couldn't open Gmail (see the worker log), so it went unread" in (
        app.failure_reason
    )
    assert "reconnect" not in app.failure_reason
    assert app.failure_reason.endswith("finish it yourself")


async def test_an_email_check_gmail_couldnt_be_read_for_says_why(harness: Harness) -> None:
    harness.adapter.email_wanted = EmailCheck(tenant="acme.example.com", since=datetime.now(UTC))
    harness.adapter.blockers = ["the site wants the account's email address confirmed first"]

    async def lapsed(
        tenant: str, since: datetime, *, reset: bool = False, **_: object
    ) -> str | None:
        raise MailUnavailable("Gmail access lapsed")

    app = await harness.application()
    assert await harness.prepare(app, verify_source=lapsed) is None

    assert app.status is ApplicationStatus.NEEDS_HUMAN
    assert app.failure_reason is not None
    assert app.failure_reason.startswith(
        "Gmail access lapsed, so Teky couldn't read the email that confirms the account"
    )
    assert "reconnect Gmail in Settings" in app.failure_reason


async def test_an_email_check_reconnecting_wont_fix_leaves_it_to_the_person(
    harness: Harness,
) -> None:
    harness.adapter.email_wanted = EmailCheck(tenant="acme.example.com", since=datetime.now(UTC))
    harness.adapter.blockers = ["the site wants the account's email address confirmed first"]

    async def broken(
        tenant: str, since: datetime, *, reset: bool = False, **_: object
    ) -> str | None:
        raise MailUnavailable("Teky couldn't open Gmail (see the worker log)", reconnect=False)

    app = await harness.application()
    assert await harness.prepare(app, verify_source=broken) is None

    assert app.failure_reason is not None
    assert "went unread; try again, or finish it yourself" in app.failure_reason


async def test_a_captcha_after_the_click_says_so(harness: Harness) -> None:
    harness.adapter.result = SubmitResult(
        confirmed=False, url=FORM_URL, blocker=CAPTCHA_AFTER_SUBMIT
    )
    app = await harness.ready()

    assert await harness.submit(app, apply_dry_run=False) is SubmitOutcome.NEEDS_HUMAN
    assert app.status is ApplicationStatus.CAPTCHA
    assert app.failure_reason is not None
    assert app.failure_reason.startswith("a CAPTCHA came up after clicking submit")
    assert "couldn't tell whether it went through" in app.failure_reason
    assert "check your email or the company's portal first" in app.failure_reason
    assert app.applied_at is not None


async def held_captcha(harness: Harness) -> Application:
    harness.adapter.result = SubmitResult(
        confirmed=False, url=FORM_URL, blocker=CAPTCHA_AFTER_SUBMIT, form_held=True
    )
    app = await harness.ready()
    assert await harness.submit(app, apply_dry_run=False) is SubmitOutcome.NEEDS_HUMAN
    return app


async def test_a_captcha_that_holds_the_form_keeps_the_click(harness: Harness) -> None:
    app = await held_captcha(harness)

    assert app.status is ApplicationStatus.CAPTCHA
    assert app.applied_at is not None
    assert await applying.captcha_held(harness.db, app)
    assert app.failure_reason is not None
    assert "didn't go through" in app.failure_reason


async def test_a_captcha_that_let_the_page_move_on_is_not_held(harness: Harness) -> None:
    harness.adapter.result = SubmitResult(
        confirmed=False, url=FORM_URL, blocker=CAPTCHA_AFTER_SUBMIT, form_held=False
    )
    app = await harness.ready()

    assert await harness.submit(app, apply_dry_run=False) is SubmitOutcome.NEEDS_HUMAN
    assert not await applying.captcha_held(harness.db, app)
    assert already_clicked(app) is not None


async def test_a_held_captcha_taken_back_from_chrome_is_a_captcha_again(
    harness: Harness,
) -> None:
    app = await held_captcha(harness)
    reason = app.failure_reason

    await send_to_chrome(harness.db, app)
    await take_back_from_chrome(harness.db, app)

    assert (app.status, app.channel) == (ApplicationStatus.CAPTCHA, ApplicationChannel.ATS)
    assert app.failure_reason == reason


async def test_a_captcha_after_submit_waits_in_review_as_needs_human(harness: Harness) -> None:
    app = await held_captcha(harness)

    [item] = await reviews_for(harness.db, app.id, ReviewStatus.PENDING)
    assert item.kind is ReviewKind.NEEDS_HUMAN


async def test_a_held_captcha_is_never_clicked_again(harness: Harness) -> None:
    app = await held_captcha(harness)
    clicked_at = app.applied_at
    assert clicked_at is not None

    await harness.approve(app, ReviewKind.NEEDS_HUMAN)
    assert await harness.submit(app, apply_dry_run=False) is SubmitOutcome.NEEDS_HUMAN

    assert harness.adapter.submits == 1
    assert app.status is ApplicationStatus.CAPTCHA
    assert app.applied_at == clicked_at
    assert app.failure_reason is not None
    assert "won't click it again" in app.failure_reason


async def test_a_held_captcha_whose_click_was_cleared_is_not_clicked_again(
    harness: Harness,
) -> None:
    # Teky used to clear applied_at when a CAPTCHA held the form; its event still shows the click.
    app = await held_captcha(harness)
    app.applied_at = None
    await harness.db.flush()

    await harness.approve(app, ReviewKind.NEEDS_HUMAN)
    assert await harness.submit(app, apply_dry_run=False) is SubmitOutcome.NEEDS_HUMAN

    assert harness.adapter.submits == 1


async def test_a_held_captcha_can_still_be_handed_over(harness: Harness) -> None:
    app = await held_captcha(harness)
    opened: list[uuid.UUID] = []

    @asynccontextmanager
    async def no_window(application_id: uuid.UUID) -> AsyncIterator[applying.Workspace]:
        opened.append(application_id)
        raise RuntimeError("no window in this test")
        yield  # pragma: no cover

    outcome = await applying.hand_off(
        harness.sessions,
        app.id,
        settings=harness.settings,
        open_window=no_window,
        adapter_for=harness.browser.adapter_for,
    )

    assert outcome is applying.HandoffOutcome.NO_WINDOW
    assert opened == [app.id]


async def test_a_held_captcha_keeps_its_daily_cap_slot(harness: Harness) -> None:
    now = datetime.now(UTC)
    app = await held_captcha(harness)

    assert await applying.submitted_today(harness.db, ZoneInfo(ZONE), now) == 1
    other = await harness.ready()
    assert await harness.submit(other, cap=1, now=now) is SubmitOutcome.CAPPED
    assert app.applied_at is not None


async def test_an_unconfirmed_submit_is_never_clicked_again(harness: Harness) -> None:
    harness.adapter.result = SubmitResult(confirmed=False, url=FORM_URL)
    app = await harness.ready()

    assert await harness.submit(app, apply_dry_run=False) is SubmitOutcome.NEEDS_HUMAN
    assert app.status is ApplicationStatus.NEEDS_HUMAN
    assert app.failure_reason is not None
    assert "no confirmation" in app.failure_reason
    clicked_at = app.applied_at
    assert clicked_at is not None

    await harness.approve(app, ReviewKind.NEEDS_HUMAN)
    assert await harness.submit(app, apply_dry_run=False) is SubmitOutcome.NEEDS_HUMAN

    assert harness.adapter.submits == 1
    assert app.applied_at == clicked_at
    assert app.failure_reason is not None
    assert "already clicked" in app.failure_reason


async def test_a_submit_with_no_button_to_click_can_be_tried_again(harness: Harness) -> None:
    harness.adapter.result = SubmitResult(
        confirmed=False, url=FORM_URL, clicked=False, blocker="no single clear submit button"
    )
    app = await harness.ready()

    assert await harness.submit(app, apply_dry_run=False) is SubmitOutcome.NEEDS_HUMAN

    assert app.failure_reason == "couldn't submit: no single clear submit button"
    assert app.applied_at is None


async def test_a_submitted_application_is_never_submitted_twice(harness: Harness) -> None:
    app = await harness.ready()
    assert await harness.submit(app, apply_dry_run=False) is SubmitOutcome.SUBMITTED

    assert await harness.submit(app, apply_dry_run=False) is SubmitOutcome.SKIPPED

    assert harness.adapter.submits == 1
    assert app.status is ApplicationStatus.SUBMITTED


async def test_the_daily_cap_counts_local_days(harness: Harness) -> None:
    now = datetime(2026, 10, 20, 15, 0, tzinfo=UTC)
    earlier = await harness.application(ApplicationStatus.SUBMITTED)
    # 11pm the day before in New York, though already the 20th in UTC.
    earlier.submitted_at = datetime(2026, 10, 20, 3, 0, tzinfo=UTC)
    today = await harness.application(ApplicationStatus.SUBMITTED)
    today.submitted_at = datetime(2026, 10, 20, 13, 0, tzinfo=UTC)
    app = await harness.ready()

    assert await harness.submit(app, cap=1, now=now) is SubmitOutcome.CAPPED
    assert app.status is ApplicationStatus.APPROVED
    assert len(harness.adapter.fills) == 1

    assert await harness.submit(app, cap=2, now=now) is SubmitOutcome.DRY_RUN


async def test_an_unconfirmed_click_today_counts_toward_the_cap(harness: Harness) -> None:
    now = datetime(2026, 10, 20, 15, 0, tzinfo=UTC)
    clicked = await harness.application(ApplicationStatus.NEEDS_HUMAN)
    clicked.applied_at = datetime(2026, 10, 20, 14, 0, tzinfo=UTC)
    app = await harness.ready()

    assert await harness.submit(app, cap=1, now=now) is SubmitOutcome.CAPPED


async def test_a_submit_stuck_in_flight_holds_no_slot_on_later_days(harness: Harness) -> None:
    stuck = await harness.application(ApplicationStatus.SUBMITTING)
    stuck.updated_at = datetime.now(UTC) - timedelta(days=30)
    await harness.db.flush()
    app = await harness.ready()

    assert await harness.submit(app, cap=1) is SubmitOutcome.DRY_RUN


async def test_a_form_teky_already_submitted_is_not_handed_over(harness: Harness) -> None:
    app = await harness.application()
    await harness.prepare(app)
    # Where the sweep leaves a submit whose worker died after the click.
    app.status = ApplicationStatus.NEEDS_HUMAN
    app.applied_at = datetime.now(UTC)
    await harness.db.flush()

    with pytest.raises(applying.AlreadyClicked, match="submit was already clicked"):
        await applying.hand_off(
            harness.sessions,
            app.id,
            settings=harness.settings,
            open_window=harness.browser.open,
            adapter_for=harness.browser.adapter_for,
        )
    assert harness.adapter.opened == [FORM_URL]
    await harness.db.refresh(app)
    assert app.handed_off_at is None


async def test_the_sweep_hands_stuck_submits_to_a_person(harness: Harness) -> None:
    now = datetime.now(UTC)
    stuck = await harness.application(ApplicationStatus.SUBMITTING)
    clicked = await harness.application(ApplicationStatus.SUBMITTING)
    clicked.applied_at = now - timedelta(hours=1)
    recent = await harness.application(ApplicationStatus.SUBMITTING)
    await harness.db.flush()
    for app in (stuck, clicked):
        app.updated_at = now - timedelta(hours=1)
    await harness.db.flush()

    moved = await applying.recover_stuck_submits(harness.db, settings=harness.settings, now=now)

    assert sorted(moved) == sorted([stuck.id, clicked.id])
    for app in (stuck, clicked, recent):
        await harness.db.refresh(app)
    assert stuck.status is ApplicationStatus.NEEDS_HUMAN
    assert stuck.failure_reason == "submitting failed: the worker stopped partway"
    assert clicked.failure_reason is not None
    assert "check whether it went through" in clicked.failure_reason
    assert recent.status is ApplicationStatus.SUBMITTING
    notes = await harness.db.scalars(
        select(Notification).where(Notification.kind == NotificationKind.NEEDS_HUMAN)
    )
    assert {n.payload["application_id"] for n in notes} >= {str(stuck.id), str(clicked.id)}


async def test_a_cancelled_submit_is_handed_to_a_person(harness: Harness) -> None:
    app = await harness.ready()
    harness.adapter.fail_open = asyncio.CancelledError()

    with pytest.raises(asyncio.CancelledError):
        await harness.submit(app, apply_dry_run=False)

    await harness.db.refresh(app)
    assert app.status is ApplicationStatus.NEEDS_HUMAN
    assert app.failure_reason == "submitting failed: it was cancelled"


async def test_submit_requires_an_approval_of_the_prepared_form(
    harness: Harness,
) -> None:
    app = await harness.application()
    await harness.prepare(app)
    await harness.approve(app)
    # Prepared again after that approval, then approved some other way than in review.
    form = await harness.form(app)
    form.prepared_at = datetime.now(UTC) + timedelta(minutes=1)
    await harness.db.flush()

    assert await harness.submit(app) is SubmitOutcome.NEEDS_HUMAN
    assert app.failure_reason == "the prepared form was never approved in review"
    assert len(harness.adapter.fills) == 1


async def test_an_application_not_approved_is_left_alone(harness: Harness) -> None:
    app = await harness.application()
    await harness.prepare(app)

    assert await harness.submit(app) is SubmitOutcome.SKIPPED
    assert app.status is ApplicationStatus.PENDING_REVIEW


async def test_a_practice_application_is_never_submitted(harness: Harness) -> None:
    app = await harness.ready()
    # Approved before it was marked practice, which approval itself refuses.
    app.practice = True
    await harness.db.flush()

    assert await harness.submit(app, apply_dry_run=False) is SubmitOutcome.SKIPPED
    assert app.status is ApplicationStatus.APPROVED
    assert harness.adapter.submits == 0
    assert await applying.due_for_submit(harness.db, prefs=prefs(cap=5)) == []


async def test_a_crash_while_submitting_goes_to_a_human(harness: Harness) -> None:
    app = await harness.ready()
    harness.adapter.fail_open = TimeoutError()

    assert await harness.submit(app, apply_dry_run=False) is SubmitOutcome.NEEDS_HUMAN

    assert app.status is ApplicationStatus.NEEDS_HUMAN
    assert app.failure_reason == "submitting failed: took longer than 300s"


async def test_a_site_refused_while_submitting_goes_to_a_human_with_the_plain_reason(
    harness: Harness,
) -> None:
    app = await harness.ready()
    harness.adapter.fail_open = SiteRefused(SITE_REFUSED)

    assert await harness.submit(app) is SubmitOutcome.NEEDS_HUMAN

    assert app.status is ApplicationStatus.NEEDS_HUMAN
    assert app.failure_reason == f"submitting failed: {SITE_REFUSED}"
    assert "SiteRefused:" not in (app.failure_reason or "")


async def test_a_private_redirect_while_preparing_goes_to_a_human_with_the_plain_reason(
    harness: Harness,
) -> None:
    app = await harness.application()
    harness.adapter.fail_open = PrivateRedirect()

    assert await harness.prepare(app) is None

    assert app.status is ApplicationStatus.NEEDS_HUMAN
    assert app.failure_reason == PRIVATE_REDIRECT
    assert "PrivateRedirect:" not in (app.failure_reason or "")


async def test_a_private_redirect_while_submitting_goes_to_a_human_with_the_plain_reason(
    harness: Harness,
) -> None:
    app = await harness.ready()
    harness.adapter.fail_open = PrivateRedirect()

    assert await harness.submit(app) is SubmitOutcome.NEEDS_HUMAN

    assert app.status is ApplicationStatus.NEEDS_HUMAN
    assert app.failure_reason == f"submitting failed: {PRIVATE_REDIRECT}"
    assert "PrivateRedirect:" not in (app.failure_reason or "")


async def test_a_private_redirect_after_the_dry_run_goes_to_a_human_with_the_plain_reason(
    harness: Harness,
) -> None:
    app = await harness.ready()
    harness.browser.fail_close = PrivateRedirect()

    assert await harness.submit(app) is SubmitOutcome.NEEDS_HUMAN

    assert app.status is ApplicationStatus.NEEDS_HUMAN
    assert app.failure_reason == f"submitting failed: {PRIVATE_REDIRECT}"
    notes = (
        await harness.db.scalars(
            select(Notification).where(Notification.kind == NotificationKind.NEEDS_HUMAN)
        )
    ).all()
    assert DRY_RUN_REASON not in [n.payload.get("reason") for n in notes]


async def test_a_private_redirect_after_a_refill_problem_goes_to_a_human_with_the_plain_reason(
    harness: Harness,
) -> None:
    app = await harness.ready()
    harness.adapter.blockers = ["recaptcha challenge"]
    harness.browser.fail_close = PrivateRedirect()

    assert await harness.submit(app, apply_dry_run=False) is SubmitOutcome.NEEDS_HUMAN

    assert app.status is ApplicationStatus.NEEDS_HUMAN
    assert app.failure_reason == f"submitting failed: {PRIVATE_REDIRECT}"


async def test_a_failure_closing_the_window_after_the_dry_run_keeps_the_dry_run(
    harness: Harness,
) -> None:
    app = await harness.ready()
    harness.browser.fail_close = RuntimeError("trace not saved")

    assert await harness.submit(app) is SubmitOutcome.DRY_RUN

    assert app.status is ApplicationStatus.NEEDS_HUMAN
    assert app.failure_reason == DRY_RUN_REASON
    assert "dry_run" in [e.kind for e in await events_for(harness.db, app.id)]


async def test_a_close_failure_after_a_confirmed_submit_stays_submitted(
    harness: Harness,
) -> None:
    app = await harness.ready()
    harness.browser.fail_close = RuntimeError("trace not saved")

    assert await harness.submit(app, apply_dry_run=False) is SubmitOutcome.SUBMITTED

    assert app.status is ApplicationStatus.SUBMITTED
    assert app.submitted_at is not None
    assert app.failure_reason is None
    assert "submitted" in await harness.event_kinds(app)
    assert (await harness.form(app)).confirmation_text == "Thanks for applying!"


async def test_a_screenshot_failure_after_a_confirmed_submit_stays_submitted(
    harness: Harness,
) -> None:
    app = await harness.ready()
    harness.browser.fail_screenshot = RuntimeError("screenshot failed")

    assert await harness.submit(app, apply_dry_run=False) is SubmitOutcome.SUBMITTED

    assert app.status is ApplicationStatus.SUBMITTED
    assert app.submitted_at is not None
    assert app.failure_reason is None
    assert "submitted" in await harness.event_kinds(app)
    form = await harness.form(app)
    assert form.confirmation_text == "Thanks for applying!"
    assert form.final_screenshot_path is None


async def test_a_cancel_while_closing_after_a_confirmed_submit_stays_submitted(
    harness: Harness,
) -> None:
    app = await harness.ready()
    harness.browser.fail_close = asyncio.CancelledError()  # type: ignore[assignment]

    with pytest.raises(asyncio.CancelledError):
        await harness.submit(app, apply_dry_run=False)

    await harness.db.refresh(app)
    assert app.status is ApplicationStatus.SUBMITTED
    assert app.failure_reason is None
    assert "submitted" in await harness.event_kinds(app)


async def test_a_cancel_while_closing_after_an_unconfirmed_submit_goes_to_a_human(
    harness: Harness,
) -> None:
    harness.adapter.result = SubmitResult(confirmed=False, url=FORM_URL)
    app = await harness.ready()
    harness.browser.fail_close = asyncio.CancelledError()  # type: ignore[assignment]

    with pytest.raises(asyncio.CancelledError):
        await harness.submit(app, apply_dry_run=False)

    await harness.db.refresh(app)
    assert app.status is ApplicationStatus.NEEDS_HUMAN
    assert "submitted" not in await harness.event_kinds(app)


async def test_a_backstop_while_closing_after_a_confirmed_submit_stays_submitted(
    harness: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(submitting, "_CLOSE_GRACE_S", 0.1)
    app = await harness.ready()
    harness.browser.close_delay = 10

    outcome = await harness.submit(app, apply_dry_run=False, apply_deadline=0.2)

    assert outcome is SubmitOutcome.SUBMITTED
    assert app.status is ApplicationStatus.SUBMITTED
    assert "submitted" in await harness.event_kinds(app)


async def test_a_private_redirect_closing_after_a_confirmed_submit_goes_to_a_human(
    harness: Harness,
) -> None:
    app = await harness.ready()
    harness.browser.fail_close = PrivateRedirect()

    assert await harness.submit(app, apply_dry_run=False) is SubmitOutcome.NEEDS_HUMAN

    assert app.status is ApplicationStatus.NEEDS_HUMAN
    assert app.failure_reason is not None
    assert app.failure_reason.startswith(f"submitting failed: {PRIVATE_REDIRECT}")
    assert "submitted" not in await harness.event_kinds(app)


async def test_a_cancel_after_a_private_hop_after_a_confirmed_submit_goes_to_a_human(
    harness: Harness,
) -> None:
    app = await harness.ready()
    harness.browser.fail_close = PrivateRedirect()
    harness.browser.hang_after_fail = 10

    task = asyncio.create_task(harness.submit(app, apply_dry_run=False))
    await asyncio.wait_for(harness.browser.failing.wait(), 5)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    await harness.db.refresh(app)
    assert app.status is ApplicationStatus.NEEDS_HUMAN
    assert app.failure_reason is not None
    assert app.failure_reason.startswith(f"submitting failed: {PRIVATE_REDIRECT}")
    assert "submitted" not in await harness.event_kinds(app)


async def test_an_unchecked_redirect_closing_after_a_confirmed_submit_stays_submitted(
    harness: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    # configure_logging caches the module's logger on first use, which hides it from
    # capture_logs() once another test has set logging up again.
    monkeypatch.setattr(submitting, "log", structlog.get_logger())
    app = await harness.ready()
    harness.browser.fail_close = PrivateRedirect(["bad.example"], unchecked=True)

    with capture_logs() as logs:
        outcome = await harness.submit(app, apply_dry_run=False)

    assert outcome is SubmitOutcome.SUBMITTED
    assert app.status is ApplicationStatus.SUBMITTED
    assert "submitted" in await harness.event_kinds(app)
    warned = [e for e in logs if e["event"] == "apply.redirect_unchecked_after_submit"]
    assert len(warned) == 1
    assert warned[0]["hosts"] == ["bad.example"]
    assert warned[0]["log_level"] == "warning"


async def test_a_cancel_after_an_unchecked_redirect_after_a_confirmed_submit_stays_submitted(
    harness: Harness,
) -> None:
    app = await harness.ready()
    harness.browser.fail_close = PrivateRedirect(["bad.example"], unchecked=True)
    harness.browser.hang_after_fail = 10

    task = asyncio.create_task(harness.submit(app, apply_dry_run=False))
    await asyncio.wait_for(harness.browser.failing.wait(), 5)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    await harness.db.refresh(app)
    assert app.status is ApplicationStatus.SUBMITTED
    assert "submitted" in await harness.event_kinds(app)


async def test_an_unchecked_redirect_while_submitting_goes_to_a_human_with_the_plain_reason(
    harness: Harness,
) -> None:
    app = await harness.ready()
    harness.adapter.fail_open = PrivateRedirect(["bad.example"], unchecked=True)

    assert await harness.submit(app) is SubmitOutcome.NEEDS_HUMAN

    assert app.status is ApplicationStatus.NEEDS_HUMAN
    assert app.failure_reason == f"submitting failed: {UNCHECKED_REDIRECT}"


async def test_an_unchecked_redirect_while_preparing_goes_to_a_human_with_the_plain_reason(
    harness: Harness,
) -> None:
    app = await harness.application()
    harness.adapter.fail_open = PrivateRedirect(["bad.example"], unchecked=True)

    assert await harness.prepare(app) is None

    assert app.status is ApplicationStatus.NEEDS_HUMAN
    assert app.failure_reason == UNCHECKED_REDIRECT


async def test_a_real_private_hop_beats_an_unchecked_one_after_a_confirmed_submit(
    harness: Harness,
) -> None:
    app = await harness.ready()
    # A close failure that hides both: an unchecked hop as its cause, a real one as context.
    err = RuntimeError("trace not saved")
    err.__cause__ = PrivateRedirect(["bad.example"], unchecked=True)
    err.__context__ = PrivateRedirect(["10.0.0.1"])
    harness.browser.fail_close = err

    assert await harness.submit(app, apply_dry_run=False) is SubmitOutcome.NEEDS_HUMAN

    assert app.status is ApplicationStatus.NEEDS_HUMAN
    assert app.failure_reason is not None
    assert app.failure_reason.startswith(f"submitting failed: {PRIVATE_REDIRECT}")
    assert "submitted" not in await harness.event_kinds(app)


async def test_a_close_failure_after_an_unconfirmed_click_goes_to_a_human(
    harness: Harness,
) -> None:
    harness.adapter.result = SubmitResult(confirmed=False, url=FORM_URL)
    app = await harness.ready()
    harness.browser.fail_close = RuntimeError("trace not saved")

    assert await harness.submit(app, apply_dry_run=False) is SubmitOutcome.NEEDS_HUMAN

    assert app.status is ApplicationStatus.NEEDS_HUMAN
    assert app.failure_reason is not None
    assert app.failure_reason.startswith("submitting failed: RuntimeError: trace not saved")
    assert "check whether it went through" in app.failure_reason
    assert "submitted" not in await harness.event_kinds(app)


def _hidden_by_a_close_failure() -> RuntimeError:
    try:
        try:
            raise PrivateRedirect()
        except PrivateRedirect:
            raise RuntimeError("trace not saved")  # noqa: B904
    except RuntimeError as err:
        return err


@pytest.mark.parametrize("how", ["context", "cause"])
async def test_a_private_redirect_hidden_by_a_close_failure_still_goes_to_a_human(
    harness: Harness, how: str
) -> None:
    app = await harness.ready()
    if how == "context":
        err = _hidden_by_a_close_failure()
        assert isinstance(err.__context__, PrivateRedirect)
    else:
        err = RuntimeError("trace not saved")
        err.__cause__ = PrivateRedirect()
    harness.browser.fail_close = err

    assert await harness.submit(app) is SubmitOutcome.NEEDS_HUMAN

    assert app.status is ApplicationStatus.NEEDS_HUMAN
    assert app.failure_reason == f"submitting failed: {PRIVATE_REDIRECT}"
    assert "dry_run" not in await harness.event_kinds(app)


async def test_a_window_closing_past_the_deadline_keeps_the_dry_run(harness: Harness) -> None:
    app = await harness.ready()
    harness.browser.close_delay = 0.5

    assert await harness.submit(app, apply_deadline=0.2) is SubmitOutcome.DRY_RUN

    assert app.status is ApplicationStatus.NEEDS_HUMAN
    assert app.failure_reason == DRY_RUN_REASON
    assert "dry_run" in await harness.event_kinds(app)


async def test_a_window_that_never_closes_still_stops_after_the_grace(
    harness: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(submitting, "_CLOSE_GRACE_S", 0.1)
    app = await harness.ready()
    harness.browser.close_delay = 10

    assert await harness.submit(app, apply_deadline=0.2) is SubmitOutcome.NEEDS_HUMAN

    assert app.status is ApplicationStatus.NEEDS_HUMAN
    assert app.failure_reason == "submitting failed: took longer than 0.3s"


async def test_a_backstop_after_a_private_hop_says_private_redirect(
    harness: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(submitting, "_CLOSE_GRACE_S", 0.1)
    app = await harness.ready()
    harness.browser.fail_close = PrivateRedirect()
    harness.browser.hang_after_fail = 10

    assert await harness.submit(app, apply_deadline=0.2) is SubmitOutcome.NEEDS_HUMAN

    assert app.status is ApplicationStatus.NEEDS_HUMAN
    assert app.failure_reason == f"submitting failed: {PRIVATE_REDIRECT}"
    assert "dry_run" not in await harness.event_kinds(app)


async def test_a_cancel_after_a_private_hop_says_private_redirect(harness: Harness) -> None:
    app = await harness.ready()
    harness.browser.fail_close = PrivateRedirect()
    harness.browser.hang_after_fail = 10

    task = asyncio.create_task(harness.submit(app))
    await asyncio.wait_for(harness.browser.failing.wait(), 5)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    await harness.db.refresh(app)
    assert app.status is ApplicationStatus.NEEDS_HUMAN
    assert app.failure_reason == f"submitting failed: {PRIVATE_REDIRECT}"
    assert "dry_run" not in await harness.event_kinds(app)


async def test_the_inner_deadline_not_the_backstop_stops_a_hung_body(
    harness: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(submitting, "_CLOSE_GRACE_S", 30)
    app = await harness.ready()
    harness.adapter.open_delay = 10

    async with asyncio.timeout(5):
        assert await harness.submit(app, apply_deadline=0.2) is SubmitOutcome.NEEDS_HUMAN

    assert app.status is ApplicationStatus.NEEDS_HUMAN
    assert app.failure_reason == "submitting failed: took longer than 0.2s"


async def test_a_prepare_window_closing_past_the_deadline_keeps_the_form(
    harness: Harness,
) -> None:
    app = await harness.application()
    harness.browser.close_delay = 0.5

    form = await harness.prepare(app, apply_deadline=0.2)

    assert form is not None
    assert app.status is ApplicationStatus.PENDING_REVIEW


async def test_a_prepare_window_that_never_closes_stops_after_the_grace(
    harness: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(preparing, "_CLOSE_GRACE_S", 0.1)
    app = await harness.application()
    harness.browser.close_delay = 10

    assert await harness.prepare(app, apply_deadline=0.2) is None

    assert app.status is ApplicationStatus.NEEDS_HUMAN
    assert app.failure_reason == "preparing the form took longer than 0.3s"


async def test_a_backstop_after_a_private_hop_while_preparing_says_private_redirect(
    harness: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(preparing, "_CLOSE_GRACE_S", 0.1)
    app = await harness.application()
    harness.browser.fail_close = PrivateRedirect()
    harness.browser.hang_after_fail = 10

    assert await harness.prepare(app, apply_deadline=0.2) is None

    assert app.status is ApplicationStatus.NEEDS_HUMAN
    assert app.failure_reason == PRIVATE_REDIRECT


async def test_a_failure_closing_the_window_after_a_refill_problem_keeps_the_problem(
    harness: Harness,
) -> None:
    app = await harness.ready()
    harness.adapter.blockers = ["recaptcha challenge"]
    harness.browser.fail_close = RuntimeError("trace not saved")

    assert await harness.submit(app, apply_dry_run=False) is SubmitOutcome.NEEDS_HUMAN

    assert app.status is ApplicationStatus.NEEDS_HUMAN
    assert app.failure_reason == "recaptcha challenge"


async def test_needs_human_writes_a_notification_with_the_move(harness: Harness) -> None:
    harness.adapter.blockers = ["recaptcha challenge"]
    app = await harness.application()

    await harness.prepare(app)

    notes = (
        await harness.db.scalars(
            select(Notification).where(Notification.kind == NotificationKind.NEEDS_HUMAN)
        )
    ).all()
    assert [n.payload for n in notes] == [
        {"application_id": str(app.id), "reason": "recaptcha challenge", "from": "tailored"}
    ]


class TestEditingAnswers:
    async def test_an_exact_option_replaces_the_answer(self, harness: Harness) -> None:
        app = await harness.application()
        await harness.prepare(app)

        form = await edit_answers(
            harness.db, app, [AnswerEdit(field_key="#authorized", value="No")]
        )

        answer = form_sheet(form).answer_for("#authorized")
        assert answer is not None
        assert (answer.value, answer.source, answer.confidence) == ("No", "human", 1.0)
        assert form.edited_at is not None
        assert "answers_edited" in await harness.event_kinds(app)

    async def test_answering_a_blank_and_clearing_an_answer(self, harness: Harness) -> None:
        app = await harness.application()
        await harness.prepare(app)

        form = await edit_answers(
            harness.db,
            app,
            [
                AnswerEdit(field_key="#heard", value="Other"),
                AnswerEdit(field_key="#first_name", value=None),
            ],
        )

        sheet = form_sheet(form)
        assert sheet.answer_for("#heard") is not None
        assert sheet.answer_for("#first_name") is None
        assert [u.field_key for u in sheet.unanswered] == ["#first_name"]

    @pytest.mark.parametrize(
        ("key", "value", "message"),
        [
            ("#authorized", "Yes please", "isn't one of"),
            ("#authorized", "yes", "isn't one of"),
            ("#first_name", ["Jordan"], "takes text"),
            ("#resume", "resume.pdf", "documents"),
            ("#nope", "x", "no field"),
        ],
    )
    async def test_bad_edits_are_refused(
        self, harness: Harness, key: str, value: str | list[str], message: str
    ) -> None:
        app = await harness.application()
        await harness.prepare(app)

        with pytest.raises(InvalidAnswer, match=message):
            await edit_answers(harness.db, app, [AnswerEdit(field_key=key, value=value)])

    async def test_answers_are_fixed_once_approved(self, harness: Harness) -> None:
        app = await harness.ready()

        with pytest.raises(AnswersLocked):
            await edit_answers(harness.db, app, [AnswerEdit(field_key="#heard", value="Other")])


async def test_two_workers_submitting_at_once_click_once(
    committed: async_sessionmaker[AsyncSession], settings: Settings, tmp_path: Path
) -> None:
    resume = tmp_path / "resume.pdf"
    resume.write_bytes(b"%PDF-1.7 fake")
    browser = FakeBrowser(tmp_path / "shots")
    isolated = settings.model_copy(
        update={
            "artifacts_dir": tmp_path / "artifacts",
            "profile_path": FIXTURES / "profile.yaml",
            "apply_dry_run": False,
        }
    )
    async with committed() as session, session.begin():
        app_id = (await seed(session, resume)).id
    await applying.prepare_application(
        committed,
        app_id,
        settings=isolated,
        master=None,
        llm=None,
        open_workspace=browser.open,
        adapter_for=browser.adapter_for,
    )
    async with committed() as session, session.begin():
        [item] = await reviews_for(session, app_id, ReviewStatus.PENDING)
        await resolve_review(session, item, ReviewStatus.APPROVED)

    async def submit() -> SubmitOutcome:
        return await submit_application(
            committed,
            app_id,
            settings=isolated,
            prefs=prefs(),
            open_workspace=browser.open,
            adapter_for=browser.adapter_for,
        )

    outcomes = await asyncio.gather(submit(), submit())

    assert sorted(outcomes) == [SubmitOutcome.SKIPPED, SubmitOutcome.SUBMITTED]
    assert browser.adapter.submits == 1


async def test_due_for_submit_fills_only_what_the_cap_leaves(harness: Harness) -> None:
    done = await harness.application(ApplicationStatus.SUBMITTED)
    done.submitted_at = datetime.now(UTC)
    first = await harness.application(ApplicationStatus.APPROVED)
    second = await harness.application(ApplicationStatus.APPROVED)
    await harness.db.flush()

    due = await applying.due_for_submit(harness.db, prefs=prefs(cap=2))

    assert due in ([first.id], [second.id])
    assert await applying.due_for_submit(harness.db, prefs=prefs(cap=1)) == []


async def test_a_window_that_wont_open_isnt_recorded_as_handed_off(harness: Harness) -> None:
    clearance = form()[0].model_copy(
        update={"key": "#clearance", "label": "Describe your clearance", "kind": "textarea"}
    )
    harness.adapter.pages = [[*form(), clearance]]
    app = await harness.application()
    await harness.prepare(app)
    assert app.status is ApplicationStatus.NEEDS_HUMAN

    @asynccontextmanager
    async def no_window(application_id: uuid.UUID) -> AsyncIterator[applying.Workspace]:
        raise RuntimeError("Chrome on Windows didn't open its DevTools port")
        yield  # pragma: no cover

    outcome = await applying.hand_off(
        harness.sessions,
        app.id,
        settings=harness.settings,
        open_window=no_window,
        adapter_for=harness.browser.adapter_for,
    )

    assert outcome is applying.HandoffOutcome.NO_WINDOW
    await harness.db.refresh(app)
    assert app.handed_off_at is None
    assert app.status is ApplicationStatus.NEEDS_HUMAN
    kinds = await harness.event_kinds(app)
    assert "handoff_failed" in kinds
    assert "handed_off" not in kinds


def _taken_from(saved: str, went: str) -> Answer:
    return _taken(Answer(field_key="k", value=saved, source="profile", confidence=0.9), went)


def test_a_saved_source_path_gives_way_to_the_pill_the_menu_already_held() -> None:
    taken = _taken_from("Job Boards > Internet - Job Boards/Search Engines", "Indeed")
    assert taken.value == "Indeed"
    assert taken.rationale == (
        "the menu holds 'Indeed' here, not 'Job Boards > Internet - Job Boards/Search Engines'"
    )


def test_taken_alias_is_saved_as_shown() -> None:
    answer = Answer(
        field_key="k",
        value="Lakemont Institute of Technology",
        aliases=["Lakemont Tech"],
        source="profile",
        confidence=0.9,
    )
    taken = _taken(answer, "Lakemont Tech")
    assert taken.value == "Lakemont Tech"
    assert taken.rationale == (
        "the list names 'Lakemont Institute of Technology' as 'Lakemont Tech'"
    )
    assert _taken(answer, "Lakemont State University") is answer
    assert _taken(answer, "Lakemont Institute of Technology") is answer


def test_a_number_typed_for_a_range_keeps_the_range_saved() -> None:
    answer = Answer(
        field_key="k",
        value="$105,000 - $120,000",
        aliases=["110000"],
        source="profile",
        confidence=0.9,
    )
    report = FillReport(
        fields=[FieldFill(field_key="k", label="Salary", kind="text", expected="110000", ok=True)]
    )
    (kept,) = _as_taken([answer], report)
    assert kept.value == "$105,000 - $120,000"
    assert kept.aliases == ["110000"]


def test_a_number_typed_for_a_range_is_named_in_the_rationale() -> None:
    answer = Answer(
        field_key="k",
        value="$105,000 - $120,000",
        aliases=["110000"],
        rationale="matched 'salary'",
        source="profile",
        confidence=0.9,
    )
    report = FillReport(
        fields=[FieldFill(field_key="k", label="Salary", kind="text", expected="110000", ok=True)]
    )
    (noted,) = _as_taken([answer], report)
    assert noted.value == answer.value
    assert noted.aliases == answer.aliases
    assert "a number-only box gets 110000" in noted.rationale
    (again,) = _as_taken([noted], report)
    assert again.rationale.count("a number-only box gets 110000") == 1

    plain = FillReport(
        fields=[
            FieldFill(
                field_key="k",
                label="Salary",
                kind="text",
                expected="$105,000 - $120,000",
                ok=True,
            )
        ]
    )
    assert _as_taken([answer], plain) == [answer]


def test_taken_alias_with_an_ampersand_is_saved_as_shown() -> None:
    answer = Answer(
        field_key="k",
        value="Northfield A M University",
        aliases=["Northfield A and M University"],
        exact_name=True,
        source="profile",
        confidence=0.9,
    )
    taken = _taken(answer, "Northfield A&M University")
    assert taken.value == "Northfield A&M University"
    assert "the list names" in taken.rationale

    joined = answer.model_copy(
        update={"value": "Northfield A&M University", "aliases": ["Northfield A M University"]}
    )
    assert _taken(joined, "Northfield A and M University") is joined

    worded = joined.model_copy(update={"aliases": ["Northfield A and M University"]})
    renamed = _taken(worded, "Northfield A and M University")
    assert renamed.value == "Northfield A and M University"
    assert "the list names" in renamed.rationale


def test_taken_school_row_with_its_system_tag_is_saved_as_shown() -> None:
    answer = Answer(
        field_key="k",
        value="University at Wexley, School of Business",
        aliases=["University at Wexley"],
        exact_name=True,
        source="profile",
        confidence=0.9,
    )
    taken = _taken(answer, "University at Wexley - SUNY")
    assert taken.value == "University at Wexley - SUNY"
    assert "the list names" in taken.rationale
    # A state's code beside the name is another school.
    college = answer.model_copy(
        update={"value": "Northfield College", "aliases": ["Northfield College"]}
    )
    assert _taken(college, "Northfield College (MO)") is college


@pytest.mark.parametrize(
    ("saved", "went", "value"),
    [
        ("Job Boards > ClearanceJobs", "Job Boards > LinkedIn", "Job Boards > LinkedIn"),
        ("Job Boards > LinkedIn", "Job Boards > LinkedIn", "Job Boards > LinkedIn"),
        ("Job Boards > LinkedIn", "linkedin", "Job Boards > LinkedIn"),
        ("Company careers page", "Indeed", "Company careers page"),
    ],
)
def test_a_saved_source_path_the_page_took_as_it_is_or_swapped_for_a_sibling(
    saved: str, went: str, value: str
) -> None:
    assert _taken_from(saved, went).value == value


@pytest.mark.parametrize("went", ["Other", "Other > Other", "Other > Online > Other"])
def test_a_source_pick_the_walk_backed_out_of_is_saved_as_the_other_row_it_took(
    went: str,
) -> None:
    taken = _taken_from("Social Media", went)
    assert taken.value == went
    assert taken.rationale == (
        f"'Social Media' lists none of the sites Teky can name here; {went}, its Other row"
    )


async def test_a_form_taken_back_from_chrome_can_be_finished_in_a_window(
    harness: Harness,
) -> None:
    clearance = form()[0].model_copy(
        update={"key": "#clearance", "label": "Describe your clearance", "kind": "textarea"}
    )
    harness.adapter.pages = [[*form(), clearance]]
    app = await harness.application()
    await harness.prepare(app)
    await send_to_chrome(harness.db, app)
    await take_back_from_chrome(harness.db, app)
    opened: list[uuid.UUID] = []

    @asynccontextmanager
    async def no_window(application_id: uuid.UUID) -> AsyncIterator[applying.Workspace]:
        opened.append(application_id)
        raise RuntimeError("Chrome on Windows didn't open its DevTools port")
        yield  # pragma: no cover

    # Past every check on the application, it gets as far as opening the window.
    outcome = await applying.hand_off(
        harness.sessions,
        app.id,
        settings=harness.settings,
        open_window=no_window,
        adapter_for=harness.browser.adapter_for,
    )

    assert outcome is applying.HandoffOutcome.NO_WINDOW
    assert opened == [app.id]


THANKS_URL = FORM_URL + "/thanks"


@pytest.mark.parametrize(
    ("looks", "outcome"),
    [
        # Reads like a confirmation from the start, on the same page: never taken as one.
        ([(True, FORM_URL)], applying.HandoffOutcome.TIMED_OUT),
        # ...until the user's click takes it to a new page.
        ([(True, FORM_URL), (True, THANKS_URL)], applying.HandoffOutcome.SUBMITTED),
        # Or a page that didn't read that way at first comes to.
        ([(False, FORM_URL), (True, FORM_URL)], applying.HandoffOutcome.SUBMITTED),
    ],
)
async def test_a_hand_off_only_takes_a_confirmation_the_page_came_to(
    harness: Harness, looks: list[tuple[bool, str]], outcome: applying.HandoffOutcome
) -> None:
    clearance = form()[0].model_copy(
        update={"key": "#clearance", "label": "Describe your clearance", "kind": "textarea"}
    )
    harness.adapter.pages = [[*form(), clearance]]
    app = await harness.application()
    await harness.prepare(app)
    window = StubWindow(harness.browser.artifacts)

    async def confirmed(_: object) -> bool:
        # One look per call, the last one for good.
        look, window.stub.url = looks.pop(0) if len(looks) > 1 else looks[0]
        return look

    harness.adapter.confirmed = confirmed  # type: ignore[method-assign]

    @asynccontextmanager
    async def open_window(application_id: uuid.UUID) -> AsyncIterator[applying.Workspace]:
        yield window

    async def reveal(_: object) -> None:
        pass

    result = await applying.hand_off(
        harness.sessions,
        app.id,
        settings=harness.settings,
        open_window=open_window,
        adapter_for=harness.browser.adapter_for,
        watch_s=0.5,
        poll_s=0.01,
        linger_s=0,
        reveal=reveal,
    )

    assert result is outcome


async def test_a_hand_off_carries_on_when_gmail_cant_be_read_for_the_code(
    harness: Harness,
) -> None:
    clearance = form()[0].model_copy(
        update={"key": "#clearance", "label": "Describe your clearance", "kind": "textarea"}
    )
    harness.adapter.pages = [[*form(), clearance]]
    app = await harness.application()
    await harness.prepare(app)
    window = StubWindow(harness.browser.artifacts)
    looks = [(False, FORM_URL), (False, FORM_URL), (True, THANKS_URL)]

    async def confirmed(_: object) -> bool:
        look, window.stub.url = looks.pop(0) if len(looks) > 1 else looks[0]
        return look

    harness.adapter.confirmed = confirmed  # type: ignore[method-assign]
    harness.adapter.code_step = True
    asked: list[str] = []

    async def lapsed(company: str, since: datetime) -> str | None:
        asked.append(company)
        raise MailUnavailable("Gmail access lapsed")

    @asynccontextmanager
    async def open_window(application_id: uuid.UUID) -> AsyncIterator[applying.Workspace]:
        yield window

    async def reveal(_: object) -> None:
        pass

    result = await applying.hand_off(
        harness.sessions,
        app.id,
        settings=harness.settings,
        open_window=open_window,
        adapter_for=harness.browser.adapter_for,
        code_source=lapsed,
        watch_s=0.5,
        poll_s=0.01,
        linger_s=0,
        reveal=reveal,
    )

    # The user typed the code in themselves, and the watch saw it go through.
    assert result is applying.HandoffOutcome.SUBMITTED
    assert asked == ["Acme"]
    assert harness.adapter.codes == []


def test_an_end_date_kept_from_before_is_left_off_while_still_student_is_ticked() -> None:
    # Ashby empties End Date while Still Student? is ticked, so his earlier End Date pick would
    # only read back blank again.
    still = FormField(
        key="#_systemfield_education_history-isCurrent",
        label="Still Student?",
        kind="checkbox",
        options=["Still Student?"],
    )
    month = FormField(
        key="#_systemfield_education_history-endDate > div:nth-of-type(1) > select",
        label="End Date",
        kind="select",
        options=["April", "May"],
    )

    def his(field: FormField, value: str | list[str]) -> Answer:
        return Answer(
            field_key=field.key, value=value, source="human", confidence=1.0, rationale="his"
        )

    mapped = AnswerSheet(answers=[his(still, ["Still Student?"])], unanswered=[])
    earlier = {month.key: (month, his(month, "May"))}
    keeps_nothing = cast(Any, SimpleNamespace(kept=lambda _: False))
    sheet = _with_kept_and_earlier([still, month], mapped, keeps_nothing, earlier)
    assert sheet.answer_for(month.key) is None
    assert [u.field_key for u in sheet.unanswered] == [month.key]
