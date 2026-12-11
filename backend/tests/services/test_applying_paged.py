import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import pytest

from teky.apply.browser import PRIVATE_REDIRECT, PrivateRedirect
from teky.apply.entries import jobs, schools
from teky.apply.form import FormField
from teky.apply.profile import load_profile
from teky.apply.sheet import Answer
from teky.db.models import Application
from teky.domain.applications import ApplicationStatus
from teky.domain.enums import ReviewKind, ReviewStatus
from teky.services import applying
from teky.services.applying import (
    DRY_RUN_REASON,
    AnswerEdit,
    HandoffOutcome,
    SubmitOutcome,
    edit_answers,
    form_sheet,
)
from tests.factories import events_for, reviews_for
from tests.services.form_fakes import FORM_URL, Harness, PagedAdapter, StubWindow, form

pytestmark = pytest.mark.db

AUTHORIZED = "Are you legally authorized to work in the United States?"
CLEARANCE = FormField(
    key="#clearance", label="Describe your security clearance", kind="textarea", required=True
)
LAST_NAME = FormField(key="#last_name", label="Last Name", kind="text", required=True)
KEPT_ON_EXPERIENCE = "Workday kept My Experience: Enter a valid date"


@pytest.fixture
def adapter(harness: Harness) -> PagedAdapter:
    paged = PagedAdapter()
    harness.browser.adapter = paged
    return paged


def keys(fill: list[Answer]) -> list[str]:
    return [a.field_key for a in fill]


async def stored_keys(harness: Harness, app: Application) -> list[str]:
    return [f["key"] for f in (await harness.form(app)).fields]


async def test_prepare_fills_each_page_with_its_own_answers(
    harness: Harness, adapter: PagedAdapter
) -> None:
    app = await harness.application()

    prepared = await harness.prepare(app)

    assert prepared is not None
    assert app.status is ApplicationStatus.PENDING_REVIEW
    assert [f["key"] for f in prepared.fields] == [f.key for f in form()]
    assert adapter.filled_on == [0, 1, 2]
    assert [keys(f) for f in adapter.fills] == [
        ["#first_name", "#email"],
        ["#resume"],
        ["#authorized"],
    ]
    assert all(f["ok"] for f in prepared.fill_report)
    assert len(prepared.fill_report) == 4


async def test_an_answer_the_page_wont_take_doesnt_keep_prepare_from_the_later_pages(
    harness: Harness, adapter: PagedAdapter
) -> None:
    adapter.wrong = [{"#email"}]
    app = await harness.application()

    assert await harness.prepare(app) is None

    assert app.status is ApplicationStatus.NEEDS_HUMAN
    # One review has to cover the whole form, so every page is still read and filled in.
    assert adapter.filled_on == [0, 1, 2]
    stored = await harness.form(app)
    assert [f["key"] for f in stored.fields] == [f.key for f in form()]
    assert [(b["reason"], b["field_key"]) for b in stored.blockers] == [("fill_mismatch", "#email")]


async def test_a_form_stopped_on_one_answer_is_whole_when_it_is_approved_and_sent(
    harness: Harness, adapter: PagedAdapter
) -> None:
    adapter.wrong = [{"#email"}]
    app = await harness.application()
    assert await harness.prepare(app) is None
    await harness.approve(app, ReviewKind.NEEDS_HUMAN)

    assert await harness.submit(app, apply_dry_run=False) is SubmitOutcome.SUBMITTED

    assert adapter.submits == 1
    assert adapter.filled_on == [0, 1, 2, 0, 1, 2]


async def test_a_sign_in_on_the_next_page_still_stops_prepare_after_an_answer_that_didnt_take(
    harness: Harness, adapter: PagedAdapter
) -> None:
    adapter.wrong = [{"#email"}]
    adapter.walls = {1: ["sign in to continue"]}
    app = await harness.application()

    assert await harness.prepare(app) is None

    assert adapter.filled_on == [0]
    stored = await harness.form(app)
    assert [f["key"] for f in stored.fields] == ["#first_name", "#email"]
    assert [(b["reason"], b["detail"]) for b in stored.blockers][1:] == [
        ("page", "sign in to continue")
    ]


async def test_a_page_next_wont_leave_still_stops_prepare_after_an_answer_that_didnt_take(
    harness: Harness, adapter: PagedAdapter
) -> None:
    adapter.wrong = [{"#email"}]
    adapter.stuck = {1: KEPT_ON_EXPERIENCE}
    app = await harness.application()

    assert await harness.prepare(app) is None

    assert adapter.filled_on == [0, 1]
    stored = await harness.form(app)
    assert [b["reason"] for b in stored.blockers] == ["fill_mismatch", "page"]


async def test_a_question_left_open_on_a_page_is_reported_with_an_earlier_pages_problem(
    harness: Harness, adapter: PagedAdapter
) -> None:
    adapter.wrong = [{"#email"}]
    adapter.paged[1].append(CLEARANCE)
    app = await harness.application()

    assert await harness.prepare(app) is None

    assert adapter.filled_on == [0, 1]
    assert adapter.at == 1
    stored = await harness.form(app)
    assert [(b["reason"], b["field_key"]) for b in stored.blockers] == [
        ("fill_mismatch", "#email"),
        ("required_unanswered", "#clearance"),
    ]


async def test_a_last_page_with_nothing_to_fill_in_is_still_a_form(
    harness: Harness, adapter: PagedAdapter
) -> None:
    # Workday ends on a Review page with only the submit on it.
    adapter.paged.append([])
    app = await harness.ready()
    assert await stored_keys(harness, app) == [f.key for f in form()]

    assert await harness.submit(app, apply_dry_run=False) is SubmitOutcome.SUBMITTED

    assert adapter.submits == 1
    assert adapter.filled_on == [0, 1, 2, 3, 0, 1, 2, 3]
    assert adapter.at == 3


async def test_a_required_question_with_no_answer_keeps_prepare_on_its_page(
    harness: Harness, adapter: PagedAdapter
) -> None:
    adapter.paged[1].append(CLEARANCE)
    app = await harness.application()

    assert await harness.prepare(app) is None

    assert app.status is ApplicationStatus.NEEDS_HUMAN
    assert adapter.filled_on == [0, 1]
    assert adapter.at == 1
    stored = await harness.form(app)
    assert [f["key"] for f in stored.fields] == ["#first_name", "#email", "#resume", "#clearance"]
    assert [(b["reason"], b["field_key"]) for b in stored.blockers] == [
        ("required_unanswered", "#clearance")
    ]


async def test_a_page_that_next_wont_leave_stops_prepare_with_the_sites_reason(
    harness: Harness, adapter: PagedAdapter
) -> None:
    adapter.stuck = {1: KEPT_ON_EXPERIENCE}
    app = await harness.application()

    assert await harness.prepare(app) is None

    assert app.status is ApplicationStatus.NEEDS_HUMAN
    assert app.failure_reason == KEPT_ON_EXPERIENCE
    assert adapter.filled_on == [0, 1]
    stored = await harness.form(app)
    assert [f["key"] for f in stored.fields] == ["#first_name", "#email", "#resume"]
    assert stored.blockers == [{"reason": "page", "detail": KEPT_ON_EXPERIENCE, "field_key": None}]


async def test_a_sign_in_on_the_page_next_reaches_stops_prepare_before_reading_it(
    harness: Harness, adapter: PagedAdapter
) -> None:
    adapter.walls = {1: ["sign in to continue"]}
    app = await harness.application()

    assert await harness.prepare(app) is None

    assert app.failure_reason == "sign in to continue"
    assert adapter.filled_on == [0]
    assert await stored_keys(harness, app) == ["#first_name", "#email"]


async def test_a_page_that_cant_be_read_keeps_what_the_earlier_pages_took(
    harness: Harness, adapter: PagedAdapter
) -> None:
    adapter.unreadable = {1: "Workday never finished drawing My Experience"}
    app = await harness.application()

    assert await harness.prepare(app) is None

    assert app.failure_reason == "Workday never finished drawing My Experience"
    stored = await harness.form(app)
    assert [f["key"] for f in stored.fields] == ["#first_name", "#email"]
    assert [f["field_key"] for f in stored.fill_report] == ["#first_name", "#email"]


async def test_entries_a_page_was_left_short_of_stop_prepare_after_filling_it(
    harness: Harness, adapter: PagedAdapter
) -> None:
    adapter.short = {1: ["Work Experience: added 1 of 2 entries"]}
    app = await harness.application()

    assert await harness.prepare(app) is None

    assert app.failure_reason == "Work Experience: added 1 of 2 entries"
    assert adapter.filled_on == [0, 1]


async def test_each_page_is_handed_the_resumes_jobs_and_schools(
    harness: Harness, adapter: PagedAdapter
) -> None:
    app = await harness.application()

    await harness.prepare(app)

    profile = load_profile(harness.settings.profile_path)
    resume = (jobs(profile, harness.master), schools(profile, harness.master))
    assert resume[0]
    assert resume[1]
    assert adapter.resumes == [resume] * len(adapter.paged)


async def test_a_persons_answer_for_a_page_not_reached_waits_for_the_next_prepare(
    harness: Harness, adapter: PagedAdapter
) -> None:
    adapter.paged[2].append(CLEARANCE)
    app = await harness.application()
    await harness.prepare(app)
    await edit_answers(harness.db, app, [AnswerEdit(field_key="#clearance", value="None held")])

    adapter.stuck = {0: "Workday didn't move on from My Information"}
    assert await harness.prepare(app) is None

    stored = await harness.form(app)
    assert [f["key"] for f in stored.fields] == ["#first_name", "#email", "#clearance"]
    [kept] = [a for a in form_sheet(stored).answers if a.field_key == "#clearance"]
    assert (kept.value, kept.source) == ("None held", "human")

    adapter.stuck = {}
    assert await harness.prepare(app) is not None

    assert app.status is ApplicationStatus.PENDING_REVIEW
    assert [a.value for a in adapter.fills[-1] if a.field_key == "#clearance"] == ["None held"]


async def test_a_question_a_page_adds_once_filled_is_answered_before_moving_on(
    harness: Harness, adapter: PagedAdapter
) -> None:
    adapter.reveals = {1: [LAST_NAME]}
    app = await harness.application()

    assert await harness.prepare(app) is not None

    assert adapter.filled_on == [0, 1, 1, 2]
    assert keys(adapter.fills[2]) == ["#last_name"]
    assert await stored_keys(harness, app) == [
        "#first_name",
        "#email",
        "#resume",
        "#last_name",
        "#authorized",
        "#heard",
    ]

    await harness.approve(app)
    assert await harness.submit(app, apply_dry_run=False) is SubmitOutcome.SUBMITTED

    assert adapter.filled_on[4:] == [0, 1, 1, 2]
    assert [keys(f) for f in adapter.fills[5:7]] == [["#resume"], ["#last_name"]]


async def test_what_the_site_read_off_the_resume_stands_where_teky_has_no_answer(
    harness: Harness, adapter: PagedAdapter
) -> None:
    first = adapter.paged[0][0].model_copy(update={"current_value": "Misread"})
    adapter.paged[0][0] = first
    adapter.paged[1].append(CLEARANCE.model_copy(update={"current_value": "None held"}))
    adapter.keeps = {"#first_name", "#clearance"}
    app = await harness.application()

    prepared = await harness.prepare(app)

    assert prepared is not None
    answers = {a.field_key: a for a in form_sheet(prepared).answers}
    assert (answers["#clearance"].value, answers["#clearance"].source) == ("None held", "resume")
    # The profile's own answer wins over the site's read.
    assert answers["#first_name"].value == "Jordan"
    assert answers["#first_name"].source != "resume"


async def test_a_value_already_on_the_page_is_no_answer_unless_the_site_read_it(
    harness: Harness, adapter: PagedAdapter
) -> None:
    adapter.paged[1].append(CLEARANCE.model_copy(update={"current_value": "None held"}))
    app = await harness.application()

    assert await harness.prepare(app) is None

    stored = await harness.form(app)
    assert [(b["reason"], b["field_key"]) for b in stored.blockers] == [
        ("required_unanswered", "#clearance")
    ]


async def test_a_submit_refills_page_by_page_and_clicks_once(
    harness: Harness, adapter: PagedAdapter
) -> None:
    app = await harness.ready()

    assert await harness.submit(app, apply_dry_run=False) is SubmitOutcome.SUBMITTED

    assert adapter.submits == 1
    assert adapter.filled_on == [0, 1, 2, 0, 1, 2]
    assert adapter.fills[3:] == adapter.fills[:3]
    assert adapter.exact == [False, False, False, True, True, True]


async def test_a_reviewed_question_gone_from_its_page_is_reported_after_the_last_page(
    harness: Harness, adapter: PagedAdapter
) -> None:
    app = await harness.ready()
    adapter.paged[2] = adapter.paged[2][1:]

    assert await harness.submit(app, apply_dry_run=False) is SubmitOutcome.NEEDS_HUMAN

    assert adapter.submits == 0
    assert adapter.filled_on[3:] == [0, 1, 2]
    assert app.failure_reason == f"{AUTHORIZED}: no longer on the form"


async def test_a_new_field_on_a_later_page_stops_the_refill_there(
    harness: Harness, adapter: PagedAdapter
) -> None:
    app = await harness.ready()
    adapter.paged[1].append(FormField(key="#pronouns", label="Pronouns", kind="text"))

    assert await harness.submit(app, apply_dry_run=False) is SubmitOutcome.NEEDS_HUMAN

    assert adapter.submits == 0
    assert adapter.filled_on[3:] == [0, 1]
    assert app.failure_reason == "Pronouns: a new field since the form was prepared"


async def test_a_page_that_next_wont_leave_on_refill_goes_to_a_human(
    harness: Harness, adapter: PagedAdapter
) -> None:
    app = await harness.ready()
    adapter.stuck = {1: KEPT_ON_EXPERIENCE}

    assert await harness.submit(app, apply_dry_run=False) is SubmitOutcome.NEEDS_HUMAN

    assert adapter.submits == 0
    assert adapter.filled_on[3:] == [0, 1]
    assert app.failure_reason == KEPT_ON_EXPERIENCE


async def test_a_captcha_on_a_page_the_refill_reaches_goes_to_a_human(
    harness: Harness, adapter: PagedAdapter
) -> None:
    app = await harness.ready()
    adapter.walls = {2: ["recaptcha challenge"]}

    assert await harness.submit(app, apply_dry_run=False) is SubmitOutcome.NEEDS_HUMAN

    assert adapter.submits == 0
    assert adapter.filled_on[3:] == [0, 1]
    assert app.failure_reason == "recaptcha challenge"


async def test_a_page_that_cant_be_read_on_refill_goes_to_a_human(
    harness: Harness, adapter: PagedAdapter
) -> None:
    app = await harness.ready()
    adapter.unreadable = {1: "Workday never finished drawing My Experience"}

    assert await harness.submit(app, apply_dry_run=False) is SubmitOutcome.NEEDS_HUMAN

    assert adapter.submits == 0
    assert adapter.filled_on[3:] == [0]
    assert app.failure_reason == "Workday never finished drawing My Experience"


async def hand_off(harness: Harness, app: Application, window: StubWindow) -> HandoffOutcome:
    @asynccontextmanager
    async def open_window(application_id: uuid.UUID) -> AsyncIterator[applying.Workspace]:
        yield window

    async def reveal(_: object) -> None:
        pass

    return await applying.hand_off(
        harness.sessions,
        app.id,
        settings=harness.settings,
        open_window=open_window,
        adapter_for=harness.browser.adapter_for,
        watch_s=0.05,
        poll_s=0.01,
        linger_s=0,
        reveal=reveal,
    )


async def dry_run(harness: Harness) -> Application:
    """Where a real application stands when its window is opened: reviewed, refilled once,
    stopped short of the submit."""
    app = await harness.ready()
    assert await harness.submit(app) is SubmitOutcome.DRY_RUN
    assert app.failure_reason == DRY_RUN_REASON
    return app


async def test_a_private_redirect_during_a_hand_off_leaves_it_with_a_human_with_the_plain_reason(
    harness: Harness, adapter: PagedAdapter
) -> None:
    app = await dry_run(harness)
    window = StubWindow(harness.browser.artifacts)

    @asynccontextmanager
    async def open_window(application_id: uuid.UUID) -> AsyncIterator[applying.Workspace]:
        yield window
        raise PrivateRedirect()

    async def reveal(_: object) -> None:
        pass

    outcome = await applying.hand_off(
        harness.sessions,
        app.id,
        settings=harness.settings,
        open_window=open_window,
        adapter_for=harness.browser.adapter_for,
        watch_s=0.05,
        poll_s=0.01,
        linger_s=0,
        reveal=reveal,
    )

    await harness.db.refresh(app)
    assert outcome is HandoffOutcome.STOPPED
    assert app.status is ApplicationStatus.NEEDS_HUMAN
    assert app.failure_reason == PRIVATE_REDIRECT
    assert "handoff_stopped" in [e.kind for e in await events_for(harness.db, app.id)]
    assert adapter.submits == 0


async def test_a_private_redirect_during_a_hand_off_restates_the_pending_review(
    harness: Harness, adapter: PagedAdapter
) -> None:
    app = await dry_run(harness)
    window = StubWindow(harness.browser.artifacts)

    @asynccontextmanager
    async def open_window(application_id: uuid.UUID) -> AsyncIterator[applying.Workspace]:
        yield window
        raise PrivateRedirect()

    async def reveal(_: object) -> None:
        pass

    await applying.hand_off(
        harness.sessions,
        app.id,
        settings=harness.settings,
        open_window=open_window,
        adapter_for=harness.browser.adapter_for,
        watch_s=0.05,
        poll_s=0.01,
        linger_s=0,
        reveal=reveal,
    )

    [item] = await reviews_for(harness.db, app.id, ReviewStatus.PENDING)
    await harness.db.refresh(item)
    assert item.kind is ReviewKind.NEEDS_HUMAN
    assert item.reason == PRIVATE_REDIRECT


async def test_a_private_redirect_after_the_user_submits_in_the_hand_off_leaves_it_submitted(
    harness: Harness, adapter: PagedAdapter
) -> None:
    app = await dry_run(harness)
    window = StubWindow(harness.browser.artifacts)
    looks = [(False, FORM_URL), (True, FORM_URL + "/thanks")]

    async def confirmed(_: object) -> bool:
        look, window.stub.url = looks.pop(0) if len(looks) > 1 else looks[0]
        return look

    adapter.confirmed = confirmed  # type: ignore[method-assign]

    @asynccontextmanager
    async def open_window(application_id: uuid.UUID) -> AsyncIterator[applying.Workspace]:
        yield window
        raise PrivateRedirect()

    async def reveal(_: object) -> None:
        pass

    outcome = await applying.hand_off(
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

    await harness.db.refresh(app)
    assert outcome is HandoffOutcome.SUBMITTED
    assert app.status is ApplicationStatus.SUBMITTED
    assert app.submitted_at is not None
    assert app.failure_reason is None
    assert "handoff_stopped" not in [e.kind for e in await events_for(harness.db, app.id)]
    assert adapter.submits == 0


async def test_a_hand_off_fills_every_page_and_leaves_the_last_one_unsubmitted(
    harness: Harness, adapter: PagedAdapter
) -> None:
    app = await dry_run(harness)
    window = StubWindow(harness.browser.artifacts)

    assert await hand_off(harness, app, window) is HandoffOutcome.TIMED_OUT

    assert adapter.filled_on[6:] == [0, 1, 2]
    assert adapter.fills[6:] == adapter.fills[:3]
    assert adapter.exact[6:] == [True, True, True]
    assert adapter.at == 2
    assert adapter.submits == 0
    assert "handoff_unfilled" not in await harness.event_kinds(app)
    assert window.stub.ran == []


async def test_a_hand_off_goes_on_past_an_answer_that_didnt_take_and_points_it_out(
    harness: Harness, adapter: PagedAdapter
) -> None:
    app = await dry_run(harness)
    adapter.wrong = [{"#email"}]
    window = StubWindow(harness.browser.artifacts)

    assert await hand_off(harness, app, window) is HandoffOutcome.TIMED_OUT

    assert adapter.filled_on[6:] == [0, 1, 2]
    [event] = [e for e in await events_for(harness.db, app.id) if e.kind == "handoff_unfilled"]
    assert event.payload == {"fields": ["Email: the page shows a different value"]}
    assert window.stub.ran == [[["#email"], ["Email"]]]


async def test_a_hand_off_stops_filling_on_the_page_next_wont_leave(
    harness: Harness, adapter: PagedAdapter
) -> None:
    app = await dry_run(harness)
    adapter.stuck = {1: KEPT_ON_EXPERIENCE}
    window = StubWindow(harness.browser.artifacts)

    assert await hand_off(harness, app, window) is HandoffOutcome.TIMED_OUT

    assert adapter.filled_on[6:] == [0, 1]
    assert adapter.at == 1
    assert adapter.submits == 0


async def test_a_hand_off_fills_past_a_captcha_the_user_is_there_to_solve(
    harness: Harness, adapter: PagedAdapter
) -> None:
    app = await dry_run(harness)
    adapter.walls = {1: ["recaptcha challenge"]}
    window = StubWindow(harness.browser.artifacts)

    assert await hand_off(harness, app, window) is HandoffOutcome.TIMED_OUT

    assert adapter.filled_on[6:] == [0, 1, 2]


async def test_a_hand_off_stops_filling_on_a_page_that_cant_be_read(
    harness: Harness, adapter: PagedAdapter
) -> None:
    app = await dry_run(harness)
    adapter.unreadable = {1: "Workday never finished drawing My Experience"}
    window = StubWindow(harness.browser.artifacts)

    assert await hand_off(harness, app, window) is HandoffOutcome.TIMED_OUT

    assert adapter.filled_on[6:] == [0]
    assert adapter.at == 1
