import json
import os
import re
import uuid
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession

from teky.apply.adapters import POSTING_CLOSED, adapter_for
from teky.apply.adapters.base import SERVER_ERROR, SITE_DOWN
from teky.apply.adapters.generic import SUCCESSFACTORS_SIGN_IN
from teky.apply.adapters.ibm import CODE_MISSING, GOOGLE_SIGN_IN
from teky.apply.adapters.icims import ICIMS_SIGN_IN
from teky.apply.adapters.oracle import (
    ORACLE_CAPTCHA,
    ORACLE_CODE,
    ORACLE_EMAIL_GATE,
    ORACLE_GATE_ERROR,
    ORACLE_INTERNAL,
    ORACLE_REFUSED,
    ORACLE_TERMS,
)
from teky.apply.adapters.taleo import (
    taleo_account,
    taleo_known,
    taleo_made,
    taleo_no_registration,
    taleo_not_made,
    taleo_unclear,
    taleo_unknown,
    taleo_unknown_boxes,
)
from teky.apply.adapters.workday import STEP_SEPARATOR, WORKDAY_BUSY
from teky.apply.adapters.workday_account import ALREADY_APPLIED, SIGN_IN_FAILED, VERIFY_EMAIL
from teky.db.models import Application, Event, JobSourceRecord, PreparedForm
from teky.domain.applications import ApplicationStatus
from teky.domain.enums import AtsProvider, EntityType
from teky.services import practice_report as pr
from teky.services.applying import CURRENT_EMPLOYER, DRY_RUN_REASON, NO_COMPANY_LINK
from teky.services.harness_sync import STATE_FILE
from teky.services.practice import POOL_PICKED
from teky.services.practice_report import Kind, PracticeApp, RawStop
from tests.factories import make_application, make_job

S = ApplicationStatus
WHEN = datetime(2026, 11, 16, 12, 0, tzinfo=UTC)


@pytest.mark.parametrize(
    ("code", "detail", "label", "kind"),
    [
        (
            "fill_mismatch",
            "Location (City): couldn't be filled in",
            "Location (City)",
            Kind.MECHANICAL,
        ),
        ("page", "found no form to fill in", "", Kind.MECHANICAL),
        ("fill_mismatch", "Website: the page shows a different value", "Website", Kind.MECHANICAL),
        ("prepare_failed", "preparing the form failed: KeyError: 'x'", "", Kind.MECHANICAL),
        ("upload_failed", "the resume was refused", "Resume", Kind.MECHANICAL),
        ("required_unanswered", "How did you hear about us?: no answer", "", Kind.ANSWERABLE),
        ("required_unanswered", "SMS consent: no answer", "", Kind.ANSWERABLE),
        ("low_confidence", "Earliest start date: 0.40 from llm", "", Kind.ANSWERABLE),
        ("required_unanswered", "Disability status: no answer", "", Kind.PERSONAL),
        ("required_unanswered", "I affirm the above is true: no answer", "", Kind.PERSONAL),
        ("required_unanswered", "Are you bound by an NDA?: no answer", "", Kind.PERSONAL),
        ("page", "recaptcha challenge", "", Kind.POLICY),
        ("page", "datadome challenge", "", Kind.POLICY),
        ("page", "the form wants a login or a new account", "", Kind.POLICY),
        ("page", "workday requires an account", "", Kind.POLICY),
        ("no_link", NO_COMPANY_LINK, "", Kind.LINK_MISS),
        # Unknown: a question sent to a person is answerable, anything else broke.
        ("required_unanswered", "Favourite colour: no answer", "", Kind.ANSWERABLE),
        ("page", "something odd", "", Kind.MECHANICAL),
        # A question is judged by its text alone, whatever policy or breakage words are in it.
        (
            "required_unanswered",
            "Describe a technical challenge you solved: no answer",
            "",
            Kind.ANSWERABLE,
        ),
        ("required_unanswered", "GitHub login: no answer", "", Kind.ANSWERABLE),
        (
            "required_unanswered",
            "Have you ever failed a background check?: no answer",
            "",
            Kind.ANSWERABLE,
        ),
        # A crash is a breakage unless it was a host Teky never contacts.
        (
            "prepare_failed",
            "preparing the form failed: TimeoutError: no Sign in button",
            "",
            Kind.MECHANICAL,
        ),
        (
            "prepare_failed",
            "preparing the form failed: BlockedHostError: refusing to contact x.test: never",
            "",
            Kind.POLICY,
        ),
        ("page", "a reCAPTCHA challenge", "", Kind.POLICY),
        ("page", "a Turnstile challenge", "", Kind.POLICY),
        ("page", VERIFY_EMAIL, "", Kind.POLICY),
        ("page", ALREADY_APPLIED, "", Kind.POLICY),
        ("page", SIGN_IN_FAILED, "", Kind.POLICY),
        ("page", POSTING_CLOSED, "", Kind.POLICY),
        ("page", ICIMS_SIGN_IN, "", Kind.POLICY),
        ("page", taleo_account("textron.taleo.net"), "", Kind.POLICY),
        ("page", taleo_unknown("textron.taleo.net"), "", Kind.MECHANICAL),
        ("page", taleo_known("textron.taleo.net", "pat@example.com"), "", Kind.POLICY),
        ("page", taleo_made("textron.taleo.net", "pat@example.com"), "", Kind.POLICY),
        ("page", taleo_not_made("textron.taleo.net", "Try again."), "", Kind.POLICY),
        ("page", taleo_unclear("textron.taleo.net"), "", Kind.MECHANICAL),
        ("page", taleo_no_registration("textron.taleo.net"), "", Kind.MECHANICAL),
        ("page", taleo_unknown_boxes("textron.taleo.net"), "", Kind.POLICY),
        ("page", ORACLE_EMAIL_GATE, "", Kind.POLICY),
        ("page", ORACLE_TERMS, "", Kind.POLICY),
        ("page", ORACLE_REFUSED, "", Kind.POLICY),
        ("page", ORACLE_INTERNAL, "", Kind.POLICY),
        ("page", CURRENT_EMPLOYER.format(company="Riverbend Health"), "", Kind.POLICY),
        ("page", ORACLE_CAPTCHA, "", Kind.POLICY),
        (
            "page",
            f"{ORACLE_GATE_ERROR}: Something went wrong.; finish it yourself",
            "",
            Kind.POLICY,
        ),
        (
            "page",
            f"{ORACLE_CODE} pat@example.com; finish this one in your own browser",
            "",
            Kind.POLICY,
        ),
        ("page", SUCCESSFACTORS_SIGN_IN, "", Kind.POLICY),
        ("page", GOOGLE_SIGN_IN, "", Kind.POLICY),
        ("page", CODE_MISSING, "", Kind.POLICY),
        ("page", SITE_DOWN, "", Kind.POLICY),
        ("page", SERVER_ERROR.format(status=503), "", Kind.POLICY),
        ("page", f"{WORKDAY_BUSY} (HTTP 429)", "", Kind.POLICY),
        # Answerable keywords are for questions; a page error about one is a breakage.
        ("page", "Please enter a valid location", "", Kind.MECHANICAL),
        # Words inside other words don't count.
        ("required_unanswered", "Calendar link: no answer", "", Kind.ANSWERABLE),
    ],
)
def test_classify(code: str, detail: str, label: str, kind: Kind) -> None:
    assert pr.classify(code, detail, label) is kind


def test_normalize_blanks_quoted_values_and_numbers_but_keeps_apostrophes() -> None:
    assert pr.normalize("shows 'Acme Corp', not \"x\"") == "shows _, not _"
    assert pr.normalize("0.62 from llm in row 17") == "# from llm in row #"
    assert pr.normalize("Workday's page couldn't load.") == "workday's page couldn't load"


def stop(code: str, detail: str, label: str = "") -> RawStop:
    return RawStop(code, detail, label)


def app(
    ats: str,
    *stops: RawStop,
    tried: bool = True,
    filled: bool = False,
    fill: str = "",
    steps: tuple[str, ...] = (),
    reached: bool = True,
    first_fill: str = "",
    first_filled: bool = False,
) -> PracticeApp:
    return PracticeApp(
        uuid.uuid4(), ats, tried, filled, stops, fill, steps, reached, first_fill, first_filled
    )


def test_the_same_failure_on_different_jobs_is_one_cluster() -> None:
    a = app("lever", stop("fill_mismatch", "Location: couldn't be filled in", "Location"))
    b = app("lever", stop("fill_mismatch", "Location: couldn't be filled in", "Location"))
    c = app("ashby", stop("fill_mismatch", "Location: couldn't be filled in", "Location"))
    d = app("lever", stop("low_confidence", "Pronouns: 0.31 from llm"))
    e = app("lever", stop("low_confidence", "Pronouns: 0.52 from llm"))

    report = pr.build_report([a, b, c, d, e], open_jobs=0, copilot_only=0)

    sizes = [(c.adapter, c.reason, c.count) for c in report.clusters]
    assert sizes == [
        ("lever", "fill_mismatch: couldn't be filled in", 2),
        ("lever", "low_confidence: # from llm", 2),
        ("ashby", "fill_mismatch: couldn't be filled in", 1),
    ]
    assert report.clusters[0].label == "location"
    assert set(report.clusters[0].application_ids) == {a.id, b.id}


def test_unlabelled_questions_cluster_by_the_label_in_their_detail() -> None:
    a = app("lever", stop("required_unanswered", "Disability status: no answer"))
    b = app("lever", stop("required_unanswered", "Favourite colour: no answer"))
    c = app("lever", stop("required_unanswered", "Q7: no answer", "Disability status"))

    report = pr.build_report([a, b, c], open_jobs=0, copilot_only=0)

    found = {(x.label, x.kind, x.count) for x in report.clusters}
    assert found == {
        ("disability status", Kind.PERSONAL, 2),
        ("favourite colour", Kind.ANSWERABLE, 1),
    }


def test_scoreboard_counts_per_system_and_leaves_out_untried_runs() -> None:
    apps = [
        app("lever", filled=True),
        app("lever", stop("page", "found no form to fill in")),
        app("ashby", filled=True),
        app("ashby", tried=False),
    ]

    report = pr.build_report(apps, open_jobs=10, copilot_only=4)

    assert report.total == pr.Tally(2, 3)
    assert report.by_ats == {"ashby": pr.Tally(1, 1), "lever": pr.Tally(1, 2)}
    assert report.stops_by_kind["mechanical"] == 1
    assert (report.open_jobs, report.copilot_only) == (10, 4)


def _report(*apps: PracticeApp) -> pr.Report:
    return pr.build_report(list(apps), open_jobs=10, copilot_only=5)


def test_a_report_shows_the_change_since_the_last_practice_run(tmp_path: Path) -> None:
    out = tmp_path / "practice"
    first = _report(
        app("lever", filled=True, fill="1"),
        app("lever", stop("page", "found no form to fill in"), fill="1"),
    )
    summary = pr.write(first, out, tmp_path / "artifacts", WHEN)
    assert "1 of 2 (50%)" in summary
    assert "since the last practice run" not in summary
    assert "baseline" not in json.loads((out / "scoreboard.json").read_text())
    assert "since the last practice run" not in pr.write(first, out, tmp_path / "artifacts", WHEN)

    second = pr.build_report(
        [
            app("lever", filled=True, fill="1"),
            app("lever", filled=True, fill="2"),
            app("lever", stop("page", "found no form to fill in"), fill="1"),
            app("ashby", filled=True, fill="2"),
        ],
        open_jobs=10,
        copilot_only=4,
    )
    summary = pr.write(second, out, tmp_path / "artifacts", WHEN)

    assert "3 of 4 (75%), +25 pts, +2 filled, +2 tried since the last practice run" in summary
    text = (out / "scoreboard.md").read_text()
    assert "| lever | 2 of 3 | 67% | +17 pts |" in text
    assert "| ashby | 1 of 1 | 100% | new |" in text
    assert "Copilot-only (no fillable link): 4 of 10 open jobs (40%)." in text
    assert "| mechanical | 1 | +0 |" in text
    saved = json.loads((out / "scoreboard.json").read_text())
    assert saved["total"] == {"filled": 3, "tried": 4}
    assert saved["baseline"]["total"] == {"filled": 1, "tried": 2}
    assert "baseline" not in saved["baseline"]


def test_reporting_again_without_a_new_run_keeps_the_change_since_the_last_run(
    tmp_path: Path,
) -> None:
    out, artifacts = tmp_path / "practice", tmp_path / "artifacts"
    before_run = [
        app("lever", filled=True, fill="1"),
        app("lever", stop("page", "found no form to fill in"), fill="1"),
    ]
    after_run = [
        *before_run,
        app("lever", filled=True, fill="2"),
        app("ashby", filled=True, fill="2"),
    ]
    pr.write(pr.build_report(before_run, open_jobs=0, copilot_only=0), out, artifacts, WHEN)
    after = pr.build_report(after_run, open_jobs=0, copilot_only=0)

    summaries = [pr.write(after, out, artifacts, WHEN) for _ in range(3)]

    expected = "3 of 4 (75%), +25 pts, +2 filled, +2 tried since the last practice run"
    assert all(expected in summary for summary in summaries)
    text = (out / "scoreboard.md").read_text()
    assert "| lever | 2 of 3 | 67% | +17 pts |" in text
    assert "| ashby | 1 of 1 | 100% | new |" in text

    # The next practice run is compared with the state this one left behind.
    next_run = pr.build_report(
        [*after_run, app("lever", filled=True, fill="3")], open_jobs=0, copilot_only=0
    )
    summary = pr.write(next_run, out, artifacts, WHEN)
    assert "4 of 5 (80%), +5 pts, +1 filled, +1 tried since the last practice run" in summary


def test_a_run_that_changes_no_numbers_resets_the_change_to_that_run(tmp_path: Path) -> None:
    out, artifacts = tmp_path / "practice", tmp_path / "artifacts"
    run1 = _report(app("lever", filled=True, fill="1"), app("lever", fill="1"))
    run2 = _report(app("lever", filled=True, fill="1"), app("lever", filled=True, fill="2"))
    pr.write(run1, out, artifacts, WHEN)
    assert "+50 pts, +1 filled, +0 tried since" in pr.write(run2, out, artifacts, WHEN)
    # A re-prepare that fixed nothing: same numbers, newer fill.
    run3 = _report(app("lever", filled=True, fill="1"), app("lever", filled=True, fill="3"))

    summary = pr.write(run3, out, artifacts, WHEN)

    assert "2 of 2 (100%), +0 pts, +0 filled, +0 tried since the last practice run" in summary


def test_a_change_to_how_stops_are_sorted_does_not_move_the_baseline(tmp_path: Path) -> None:
    out, artifacts = tmp_path / "practice", tmp_path / "artifacts"
    before = _report(app("lever", filled=True, fill="1"))
    run = _report(
        app("lever", filled=True, fill="2"),
        app("lever", stop("page", "something odd"), fill="2"),
    )
    pr.write(before, out, artifacts, WHEN)
    first = pr.write(run, out, artifacts, WHEN)
    # Same fills, but the sorting now files that stop under another kind.
    resorted = _report(
        app("lever", filled=True, fill="2"),
        app("lever", stop("page", "recaptcha challenge"), fill="2"),
    )

    again = pr.write(resorted, out, artifacts, WHEN)

    delta = "1 of 2 (50%), -50 pts, +0 filled, +1 tried since the last practice run"
    assert delta in first
    assert delta in again
    text = (out / "scoreboard.md").read_text()
    assert "| policy | 1 | +1 |" in text
    assert "| mechanical | 0 | +0 |" in text


def test_numbers_saved_before_baselines_existed_become_the_baseline(tmp_path: Path) -> None:
    out = tmp_path / "practice"
    out.mkdir()
    (out / "scoreboard.json").write_text(
        json.dumps({"total": {"filled": 1, "tried": 2}, "by_ats": {}, "stops_by_kind": {}})
    )
    report = _report(app("lever", filled=True, fill="1"))

    summary = pr.write(report, out, tmp_path / "artifacts", WHEN)
    again = pr.write(report, out, tmp_path / "artifacts", WHEN)

    assert "1 of 1 (100%), +50 pts, +0 filled, -1 tried since the last practice run" in summary
    assert "1 of 1 (100%), +50 pts, +0 filled, -1 tried since the last practice run" in again


def test_depth_counts_each_apps_distinct_stops_and_the_steps_it_reached() -> None:
    mismatch = stop("fill_mismatch", "Location: couldn't be filled in", "Location")
    apps = [
        app("lever", filled=True),
        # The same field twice is one stop.
        app("lever", mismatch, mismatch, stop("required_unanswered", "Pronouns: no answer")),
        app("workday", stop("page", "something odd"), steps=("My Information",)),
        app(
            "workday",
            stop("required_unanswered", "Visa: no answer"),
            stop("required_unanswered", "Start date: no answer"),
            stop("upload_failed", "the resume was refused", "Resume"),
            steps=("My Information", "My Experience", "Application Questions"),
        ),
        app("workday", stop("page", "x"), tried=False, steps=("My Information", "My Experience")),
        # Stopped before any form: left out of the median, counted on their own.
        app("workday", stop("prepare_failed", "preparing the form failed: X"), reached=False),
        app("generic", stop("page", "datadome challenge"), reached=False),
    ]

    report = pr.build_report(apps, open_jobs=0, copilot_only=0)

    assert report.median_stops == 1.5
    assert report.median_stops_by_ats == {"lever": 1, "workday": 2}
    assert report.past_first_page == 1
    assert report.before_form == 2
    assert report.furthest_steps == {"My Information": 1, "Application Questions": 1}


def test_fields_with_the_same_label_in_different_entries_are_separate_stops() -> None:
    first = RawStop("required_unanswered", "Job Title: no answer", "Job Title", "WE 1 :: title")
    second = RawStop("required_unanswered", "Job Title: no answer", "Job Title", "WE 2 :: title")

    assert app("workday", first, second, first).stop_count == 2


def test_a_report_shows_depth_since_the_last_practice_run(tmp_path: Path) -> None:
    out, artifacts = tmp_path / "practice", tmp_path / "artifacts"
    two = (stop("page", "a"), stop("page", "b"))
    first = _report(
        app("workday", *two, fill="1", steps=("My Information",)),
        app("workday", *two, stop("page", "c"), fill="1", steps=("My Information",)),
    )
    summary = pr.write(first, out, artifacts, WHEN)
    assert (
        "Depth: median 2.5 stops per app that reached a form, 0 past their first page, "
        "0 stopped before any form\n"
    ) in summary

    second = _report(
        app("workday", stop("page", "a"), fill="2", steps=("My Information", "My Experience")),
        app("workday", stop("page", "a"), fill="2", steps=("My Information",)),
        app("workday", stop("prepare_failed", "x"), fill="2", reached=False),
    )
    summary = pr.write(second, out, artifacts, WHEN)

    headline, depth = summary.splitlines()[:2]
    assert headline.startswith("Filled automatically to Review: 0 of 3 (0%)")
    assert depth == (
        "Depth: median 1 stop per app that reached a form (was 2.5), 1 past their first page"
        " (+1), 1 stopped before any form (+1)"
    )
    text = (out / "scoreboard.md").read_text()
    assert depth in text
    assert "| My Experience | 1 |" in text
    saved = json.loads((out / "scoreboard.json").read_text())
    assert saved["depth"]["median_stops_on_form_by_ats"] == {"workday": 1}
    assert saved["depth"]["stopped_before_form"] == 1
    assert saved["baseline"]["depth"]["median_stops_on_form"] == 2.5
    assert isinstance(json.loads((out / "backlog.json").read_text()), list)


def test_a_baseline_from_before_depth_shows_depth_without_a_change(tmp_path: Path) -> None:
    out = tmp_path / "practice"
    out.mkdir()
    (out / "scoreboard.json").write_text(
        json.dumps({"total": {"filled": 0, "tried": 1}, "by_ats": {}, "stops_by_kind": {}})
    )
    report = _report(app("lever", stop("page", "a"), fill="1"))

    summary = pr.write(report, out, tmp_path / "artifacts", WHEN)

    assert "since the last practice run" in summary
    assert (
        "Depth: median 1 stop per app that reached a form, 0 past their first page, "
        "0 stopped before any form\n"
    ) in summary


def test_backlog_lists_clusters_with_their_traces(tmp_path: Path) -> None:
    a = app("lever", stop("page", "found no form to fill in"))
    b = app("lever", stop("page", "found no form to fill in"))
    mine = tmp_path / "artifacts" / "applications" / str(a.id)
    mine.mkdir(parents=True)
    old, new = mine / "trace-prepare-1.zip", mine / "trace-prepare-2.zip"
    old.write_bytes(b"")
    new.write_bytes(b"")
    os.utime(old, (1, 1))
    os.utime(new, (2, 2))
    (mine / "notes.txt").write_text("not a trace")

    report = pr.build_report([a, b], open_jobs=0, copilot_only=0)
    pr.write(report, tmp_path / "practice", tmp_path / "artifacts", WHEN)

    [cluster] = json.loads((tmp_path / "practice" / "backlog.json").read_text())
    assert cluster == {
        "key": "lever | found no form to fill in | ",
        "adapter": "lever",
        "reason": "found no form to fill in",
        "label": "",
        "kind": "mechanical",
        "count": 2,
        "application_ids": [str(a.id), str(b.id)],
        "traces": [str(new)],
    }


def _first(days_ago: float, filled: bool, *, tried: bool = True) -> PracticeApp:
    at = (WHEN - timedelta(days=days_ago)).strftime("%Y-%m-%dT%H:%M:%S.%f")
    return app("lever", first_fill=f"{at}|1", first_filled=filled, tried=tried)


def test_first_try_counts_apps_first_filled_in_the_last_seven_days() -> None:
    apps = [
        _first(1, True),  # first fill clean, later blocked: still a first-try fill
        _first(2, False),  # first fill blocked, later clean: not
        _first(3, False),  # a crash on the first fill: tried, not filled
        _first(8, True),  # first filled too long ago
        app("lever", tried=False),  # no fill yet
    ]
    report = pr.build_report(apps, open_jobs=0, copilot_only=0, when=WHEN)
    assert report.first_try == pr.Tally(1, 3)


def test_first_try_line_is_printed_and_saved(tmp_path: Path) -> None:
    report = pr.build_report(
        [_first(1, True), _first(2, True), _first(3, False)],
        open_jobs=0,
        copilot_only=0,
        when=WHEN,
    )
    summary = pr.write(report, tmp_path, tmp_path / "artifacts", WHEN)
    line = "First try (apps first filled in the last 7 days): 2 of 3 reached Review (67%)"
    assert line in summary.splitlines()
    assert line + "." in (tmp_path / "scoreboard.md").read_text()
    saved = json.loads((tmp_path / "scoreboard.json").read_text())
    assert saved["first_try"] == {"days": 7, "filled": 2, "tried": 3}


def test_first_try_says_so_when_no_app_is_new(tmp_path: Path) -> None:
    report = pr.build_report([_first(30, True)], open_jobs=0, copilot_only=0, when=WHEN)
    summary = pr.write(report, tmp_path, tmp_path / "artifacts", WHEN)
    assert "First try: no new apps in the last 7 days" in summary.splitlines()
    assert json.loads((tmp_path / "scoreboard.json").read_text())["first_try"]["tried"] == 0


@pytest.mark.db
async def test_collect_keeps_the_first_fill_of_each_app(db: AsyncSession) -> None:
    job = await make_job(db, company="Lever Co")
    job.apply_url = "https://jobs.lever.co/acme/1"
    clean_then_blocked = await make_application(db, job, S.NEEDS_HUMAN, practice=True)
    _fill(db, clean_then_blocked.id, "form_prepared", {"adapter": "lever", "blockers": []})
    blocker = {"reason": "required_unanswered", "detail": "Q: no answer"}
    _fill(db, clean_then_blocked.id, "form_prepared", {"adapter": "lever", "blockers": [blocker]})
    other = await make_job(db, company="Other Co")
    other.apply_url = "https://jobs.lever.co/acme/2"
    crashed_then_clean = await make_application(db, other, S.PENDING_REVIEW, practice=True)
    _fill(db, crashed_then_clean.id, "prepare_failed", {"reason": "boom"})
    _fill(db, crashed_then_clean.id, "form_prepared", {"adapter": "lever", "blockers": []})
    await db.flush()

    apps, _, _ = await pr.collect(db)

    by_id = {a.id: a for a in apps}
    one, two = by_id[clean_then_blocked.id], by_id[crashed_then_clean.id]
    assert (one.first_filled, one.filled) == (True, False)
    assert (two.first_filled, two.filled) == (False, True)


@pytest.mark.db
async def test_collect_reads_practice_runs_and_their_latest_fill(db: AsyncSession) -> None:
    lever = await make_job(db, company="Lever Co")
    lever.ats_provider = AtsProvider.LEVER
    lever.apply_url = "https://jobs.lever.co/acme/1"
    lever.ats_job_id = "1"
    board = await make_job(db, company="Board Co")
    board.apply_url = "https://www.linkedin.com/jobs/view/2"
    board.ats_job_id = None
    closed = await make_job(db, company="Old Co", closed=True)
    await db.flush()

    # First broke, then (after a fix) reached Review.
    fixed = await make_application(db, lever, S.PENDING_REVIEW, practice=True)
    _fill(db, fixed.id, "prepare_failed", {"reason": "preparing the form failed: KeyError"})
    _fill(db, fixed.id, "form_prepared", {"adapter": "lever", "blockers": []})
    # Stopped on a question; its label comes from the stored form.
    stuck = await make_application(db, closed, S.NEEDS_HUMAN, practice=True)
    stuck.failure_reason = "Disability status: no answer"
    _fill(
        db,
        stuck.id,
        "form_prepared",
        {
            "adapter": "ashby",
            "blockers": [
                {"reason": "required_unanswered", "detail": "Q7: no answer", "field_key": "#q7"}
            ],
        },
    )
    db.add(
        PreparedForm(
            application_id=stuck.id,
            adapter="ashby",
            form_url="https://x.test",
            fields=[{"key": "#q7", "label": "Disability status", "kind": "select"}],
            prepared_at=WHEN,
        )
    )
    waiting = await make_application(db, board, S.MATCHED, practice=True)
    ignored = await make_application(db, await make_job(db, company="Real Co"), S.PENDING_REVIEW)
    _fill(db, ignored.id, "prepare_failed", {"reason": "not a practice run"})
    await db.flush()

    apps, open_jobs, copilot_only = await pr.collect(db)

    by_id = {a.id: a for a in apps}
    assert set(by_id) == {fixed.id, stuck.id, waiting.id}
    assert (by_id[fixed.id].adapter, by_id[fixed.id].tried, by_id[fixed.id].filled) == (
        "lever",
        True,
        True,
    )
    assert by_id[stuck.id].stops == (
        RawStop("required_unanswered", "Q7: no answer", "Disability status", "#q7"),
    )
    assert by_id[stuck.id].adapter == "ashby"
    assert by_id[waiting.id].tried is False
    assert (open_jobs, copilot_only) == (3, 1)

    assert by_id[waiting.id].last_fill == ""
    marks = [by_id[fixed.id].last_fill, by_id[stuck.id].last_fill]
    assert all(re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{6}\|\d+", m) for m in marks)

    report = pr.build_report(apps, open_jobs=open_jobs, copilot_only=copilot_only)
    assert report.total == pr.Tally(1, 2)
    assert report.last_fill == max(marks)
    [cluster] = report.clusters
    assert (cluster.kind, cluster.label) == (Kind.PERSONAL, "disability status")


@pytest.mark.db
async def test_collect_reads_the_steps_a_stepped_form_reached(db: AsyncSession) -> None:
    job = await make_job(db)
    a = await make_application(db, job, S.NEEDS_HUMAN, practice=True)
    blocker = {"reason": "required_unanswered", "detail": "Visa: no answer", "field_key": "k3"}
    _fill(db, a.id, "form_prepared", {"adapter": "workday", "blockers": [blocker]})
    sep = STEP_SEPARATOR
    db.add(
        PreparedForm(
            application_id=a.id,
            adapter="workday",
            form_url="https://x.test",
            fields=[
                {"key": f"My Information{sep}k1", "label": "First Name"},
                {"key": f"My Information{sep}k2", "label": "Last Name"},
                {"key": f"My Experience{sep}k4", "label": "Resume"},
                {"key": f"Application Questions{sep}k3", "label": "Visa"},
            ],
            prepared_at=WHEN,
        )
    )
    # A crash after an earlier form: that form's steps aren't this fill's.
    b = await make_application(
        db, await make_job(db, company="Other Co"), S.NEEDS_HUMAN, practice=True
    )
    _fill(db, b.id, "prepare_failed", {"reason": "preparing the form failed: X"})
    db.add(
        PreparedForm(
            application_id=b.id,
            adapter="workday",
            form_url="https://x.test",
            fields=[{"key": f"My Experience{sep}k1", "label": "Resume"}],
            prepared_at=WHEN,
        )
    )
    # Stopped on its first page; a person's earlier answer on a later page is carried along.
    c = await make_application(
        db, await make_job(db, company="Third Co"), S.NEEDS_HUMAN, practice=True
    )
    blocker = {"reason": "required_unanswered", "detail": "Phone: no answer", "field_key": "k2"}
    _fill(db, c.id, "form_prepared", {"adapter": "workday", "blockers": [blocker]})
    first, later = f"My Information{sep}k1", f"Application Questions{sep}k9"
    db.add(
        PreparedForm(
            application_id=c.id,
            adapter="workday",
            form_url="https://x.test",
            fields=[
                {"key": first, "label": "First Name"},
                {"key": f"My Information{sep}k2", "label": "Phone"},
                {"key": later, "label": "Visa"},
            ],
            answers=[
                {"field_key": first, "value": "Test", "source": "profile", "confidence": 1},
                {"field_key": later, "value": "No", "source": "human", "confidence": 1},
            ],
            fill_report=[{"field_key": first, "label": "First Name", "expected": "Test"}],
            prepared_at=WHEN,
        )
    )
    await db.flush()

    apps, _, _ = await pr.collect(db)

    by_id = {x.id: x for x in apps}
    assert by_id[a.id].steps == ("My Information", "My Experience", "Application Questions")
    assert by_id[a.id].reached is True
    assert by_id[b.id].steps == ()
    assert by_id[b.id].reached is False
    assert by_id[c.id].steps == ("My Information",)


@pytest.mark.db
async def test_every_stop_is_filed_under_the_adapter_that_handles_the_form(
    db: AsyncSession,
) -> None:
    url = "https://jobs.lever.co/acme/1"
    # The job's ATS label disagrees with the adapter that fills its form.
    crashed_job = await make_job(db, company="Crash Co")
    crashed_job.apply_url, crashed_job.ats_provider = url, AtsProvider.ORACLE
    blocked_job = await make_job(db, company="Blocked Co")
    blocked_job.apply_url, blocked_job.ats_provider = url, None
    await db.flush()
    crashed = await make_application(db, crashed_job, S.NEEDS_HUMAN, practice=True)
    _fill(db, crashed.id, "prepare_failed", {"reason": "preparing the form failed: X"})
    unlinked = await make_application(db, blocked_job, S.NEEDS_HUMAN, practice=True)
    unlinked.failure_reason = NO_COMPANY_LINK
    await db.flush()

    apps, _, _ = await pr.collect(db)

    assert {a.adapter for a in apps} == {adapter_for(url).name}


@pytest.mark.db
async def test_an_application_with_no_company_link_is_a_link_miss(db: AsyncSession) -> None:
    job = await make_job(db)
    a = await make_application(db, job, S.NEEDS_HUMAN, practice=True)
    a.failure_reason = NO_COMPANY_LINK
    await db.flush()

    apps, _, _ = await pr.collect(db)

    report = pr.build_report(apps, open_jobs=0, copilot_only=0)
    assert [c.kind for c in report.clusters] == [Kind.LINK_MISS]


def _fill(db: AsyncSession, app_id: uuid.UUID, kind: str, payload: dict[str, object]) -> None:
    db.add(Event(entity_type=EntityType.APPLICATION, entity_id=app_id, kind=kind, payload=payload))


def quinn(*stops: RawStop, filled: bool = False) -> PracticeApp:
    return replace(app("workday", *stops, filled=filled), pool="quinn")


def test_quinn_type_fills_count_as_reached_when_only_his_own_details_stopped_them(
    tmp_path: Path,
) -> None:
    experience = stop("required_unanswered", "Years of experience with Workday HCM: no answer")
    salary = stop("low_confidence", "Desired salary: no confident answer")
    broke = stop("fill_mismatch", "Country: typed United States, field shows blank")
    entry = stop("required_unanswered", "Work Experience 1 Job Title: no answer")
    report = pr.build_report(
        [
            app("lever", filled=True),
            app("lever", experience),
            quinn(experience, salary),
            quinn(experience, broke),
            quinn(entry),
            quinn(filled=True),
        ],
        open_jobs=0,
        copilot_only=0,
        when=WHEN,
    )

    assert report.by_pool == {"maddox": pr.Tally(1, 2), "quinn": pr.Tally(2, 4)}
    # Only the pool split forgives them; the totals stay strict.
    assert report.total == pr.Tally(2, 6)
    summary = pr.write(report, tmp_path, tmp_path / "artifacts", WHEN)
    assert "By pool: maddox 1 of 2 (50%), quinn 2 of 4 (50%)" in summary
    saved = json.loads((tmp_path / "scoreboard.json").read_text())
    assert saved["by_pool"]["quinn"] == {"filled": 2, "tried": 4}


def test_no_pool_line_while_every_run_is_maddox_type(tmp_path: Path) -> None:
    summary = pr.write(_report(app("lever", filled=True)), tmp_path, tmp_path / "a", WHEN)
    assert "By pool" not in summary


def test_account_sync_conflicts_show_on_the_scoreboard(tmp_path: Path) -> None:
    conflict = {"tenant": "acme.wd1", "direction": "push", "kept": "a@x.com", "other": "b@x.com"}
    (tmp_path / STATE_FILE).write_text(json.dumps({"conflicts": [conflict]}))

    summary = pr.write(_report(app("lever")), tmp_path, tmp_path / "artifacts", WHEN)

    line = "Account sync conflict on acme.wd1 (push): kept a@x.com, not b@x.com"
    assert line in summary
    assert line in (tmp_path / "scoreboard.md").read_text()


@pytest.mark.db
async def test_collect_tells_quinn_type_runs_apart(db: AsyncSession) -> None:
    job = await make_job(db, company="Ba Co")
    job.apply_url = "https://jobs.lever.co/ba/1"
    await db.execute(
        update(JobSourceRecord)
        .where(JobSourceRecord.job_id == job.id)
        .values(raw={"practice_pool": "quinn"})
    )
    other = await make_job(db, company="Dev Co")
    other.apply_url = "https://jobs.lever.co/dev/1"
    ba = await make_application(db, job, S.MATCHED, practice=True)
    dev = await make_application(db, other, S.MATCHED, practice=True)
    _fill(db, ba.id, POOL_PICKED, {"pool": "quinn"})
    _fill(db, dev.id, POOL_PICKED, {"pool": "maddox"})
    # The pick, not the job's tag now, says which pool a run came from.
    await db.execute(update(JobSourceRecord).where(JobSourceRecord.job_id == job.id).values(raw={}))
    await db.flush()

    apps, _, _ = await pr.collect(db)

    assert {a.id: a.pool for a in apps} == {ba.id: "quinn", dev.id: "maddox"}


def _moved(
    db: AsyncSession,
    app_id: uuid.UUID,
    to: ApplicationStatus,
    reason: str,
    at: datetime | None = None,
) -> None:
    payload = {"from": "approved", "to": to.value, "reason": reason, "actor": "system"}
    event = Event(
        entity_type=EntityType.APPLICATION, entity_id=app_id, kind="status_changed", payload=payload
    )
    if at is not None:
        event.created_at = at
    db.add(event)


def _filled_at(db: AsyncSession, app_id: uuid.UUID, blockers: list[dict[str, str]]) -> None:
    payload = {"adapter": "greenhouse", "blockers": blockers}
    db.add(
        Event(
            entity_type=EntityType.APPLICATION,
            entity_id=app_id,
            kind="form_prepared",
            payload=payload,
            created_at=WHEN,
        )
    )


async def _stuck_real_apps(db: AsyncSession) -> dict[str, uuid.UUID]:
    question = {"reason": "required_unanswered", "detail": "Pronouns: no answer", "field_key": "p"}
    job = await make_job(db, "Platform Engineer", company="Quillfeather Labs")
    job.apply_url = "https://jobs.lever.co/quillfeather/1"
    asked = await make_application(db, job, S.NEEDS_HUMAN)
    asked.failure_reason = "Pronouns: no answer"
    _fill(db, asked.id, "form_prepared", {"adapter": "lever", "blockers": [question]})
    _moved(db, asked.id, S.NEEDS_HUMAN, "Pronouns: no answer")
    db.add(
        PreparedForm(
            application_id=asked.id,
            adapter="lever",
            form_url="https://x.test",
            fields=[{"key": "p", "label": "Pronouns"}, {"key": "n", "label": "Nickname"}],
            answers=[{"field_key": "n", "value": "Marmalade Otter"}],
            fill_report=[{"field_key": "n", "value": "Marmalade Otter", "ok": True}],
            prepared_at=WHEN,
        )
    )
    other = await make_job(db, "Data Engineer", company="Brindle Works", closed=True)
    other.apply_url = "https://jobs.lever.co/brindle/2"
    broke = await make_application(db, other, S.FAILED)
    _fill(db, broke.id, "form_prepared", {"adapter": "lever", "blockers": [question]})
    # Prepared clean and approved, then the submit stopped.
    clean = await make_application(db, await make_job(db), S.NEEDS_HUMAN)
    clean.failure_reason = "couldn't submit: CAPTCHA on the last page"
    _filled_at(db, clean.id, [])
    _moved(db, clean.id, S.NEEDS_HUMAN, clean.failure_reason, WHEN + timedelta(hours=1))
    # Stopped on a question, answered and approved without a new fill, then the submit failed.
    answered = await make_application(db, await make_job(db), S.FAILED)
    answered.failure_reason = "submitting failed: TimeoutError"
    _filled_at(db, answered.id, [question])
    _moved(db, answered.id, S.FAILED, answered.failure_reason, WHEN + timedelta(hours=1))
    never = await make_application(db, await make_job(db), S.FAILED)
    # Prepared clean and approved, then the submit stopped at a CAPTCHA.
    captcha = await make_application(db, await make_job(db), S.CAPTCHA)
    captcha.failure_reason = "a CAPTCHA came up after clicking submit, so it didn't go through"
    _filled_at(db, captcha.id, [])
    _moved(db, captcha.id, S.CAPTCHA, captcha.failure_reason, WHEN + timedelta(hours=1))
    ids = {
        "asked": asked.id,
        "broke": broke.id,
        "clean": clean.id,
        "answered": answered.id,
        "never": never.id,
        "captcha": captcha.id,
    }
    for name, status, practice in (
        ("practice", S.NEEDS_HUMAN, True),
        ("pending", S.PENDING_REVIEW, False),
        ("submitted", S.SUBMITTED, False),
        ("dry_run", S.NEEDS_HUMAN, False),
    ):
        skipped = await make_application(db, await make_job(db), status, practice=practice)
        _fill(db, skipped.id, "form_prepared", {"adapter": "greenhouse", "blockers": []})
        ids[name] = skipped.id
    dry_run = await db.get_one(Application, ids["dry_run"])
    dry_run.failure_reason = DRY_RUN_REASON
    await db.flush()
    return ids


@pytest.mark.db
async def test_collect_real_reads_only_stuck_real_applications(db: AsyncSession) -> None:
    ids = await _stuck_real_apps(db)

    real, open_jobs, copilot_only = await pr.collect(db, real=True)
    practice, _, _ = await pr.collect(db)

    stuck = {ids[n] for n in ("asked", "broke", "clean", "answered", "never", "captcha")}
    assert {a.id for a in real} == stuck
    assert {a.id for a in practice} == {ids["practice"]}
    # Only the practice scoreboard counts open jobs.
    assert (open_jobs, copilot_only) == (0, 0)
    clustered = {
        i
        for c in pr.build_report(real, open_jobs=0, copilot_only=0).clusters
        for i in c.application_ids
    }
    assert clustered == stuck


@pytest.mark.db
async def test_collect_real_files_a_stop_after_the_fill_under_its_reason(db: AsyncSession) -> None:
    ids = await _stuck_real_apps(db)

    real, _, _ = await pr.collect(db, real=True)

    report = pr.build_report(real, open_jobs=0, copilot_only=0)
    by_app: dict[uuid.UUID, set[str]] = {}
    for c in report.clusters:
        for i in c.application_ids:
            by_app.setdefault(i, set()).add(c.reason)
    assert by_app[ids["clean"]] == {"couldn't submit: captcha on the last page"}
    assert by_app[ids["answered"]] == {"submitting failed: timeouterror"}
    assert by_app[ids["captcha"]] == {
        "a captcha came up after clicking submit, so it didn't go through"
    }
    assert by_app[ids["asked"]] == by_app[ids["broke"]] == {"required_unanswered: no answer"}
    assert len(by_app[ids["never"]]) == 1


@pytest.mark.db
async def test_a_real_application_with_no_company_link_keeps_its_cluster(
    db: AsyncSession,
) -> None:
    a = await make_application(db, await make_job(db), S.NEEDS_HUMAN)
    a.failure_reason = NO_COMPANY_LINK
    _moved(db, a.id, S.NEEDS_HUMAN, NO_COMPANY_LINK)
    await db.flush()

    real, _, _ = await pr.collect(db, real=True)
    practice_like = await make_application(db, await make_job(db), S.NEEDS_HUMAN, practice=True)
    practice_like.failure_reason = NO_COMPANY_LINK
    await db.flush()
    practice, _, _ = await pr.collect(db)

    [mine] = pr.build_report(real, open_jobs=0, copilot_only=0).clusters
    [theirs] = pr.build_report(practice, open_jobs=0, copilot_only=0).clusters
    assert (mine.kind, mine.reason) == (theirs.kind, theirs.reason)


@pytest.mark.db
async def test_real_json_names_clusters_and_jobs_without_typed_values(db: AsyncSession) -> None:
    ids = await _stuck_real_apps(db)
    apps, open_jobs, copilot_only = await pr.collect(db, real=True)
    report = pr.build_report(apps, open_jobs=open_jobs, copilot_only=copilot_only)

    jobs = await pr.jobs_for(db, report)
    out = pr.real_json(report, jobs, profile=True, apps=len(apps))

    assert out["profile"] is True
    assert out["apps"] == 6
    counts = [c["count"] for c in out["clusters"]]
    assert counts == sorted(counts, reverse=True)
    first = out["clusters"][0]
    assert (first["key"], first["kind"], first["count"]) == (
        "lever | required_unanswered: no answer | pronouns",
        "answerable",
        2,
    )
    assert set(first) == {"key", "kind", "count", "app_ids", "jobs"}
    # The factory makes each job's location unique.
    assert all(j.pop("location").startswith("Remote ") for j in first["jobs"])
    # Created in one transaction, so the order between the two isn't fixed.
    assert dict(zip(first["app_ids"], first["jobs"], strict=True)) == {
        str(ids["asked"]): {
            "apply_url": "https://jobs.lever.co/quillfeather/1",
            "company": "Quillfeather Labs",
            "title": "Platform Engineer",
            "closed": False,
            "hosted_app_id": str(ids["asked"]),
        },
        str(ids["broke"]): {
            "apply_url": "https://jobs.lever.co/brindle/2",
            "company": "Brindle Works",
            "title": "Data Engineer",
            "closed": True,
            "hosted_app_id": str(ids["broke"]),
        },
    }
    text = json.dumps(out).lower()
    for private in ("marmalade", "otter", "trace", "screenshot"):
        assert private not in text


def test_real_json_with_nothing_stuck_is_empty() -> None:
    report = pr.build_report([], open_jobs=0, copilot_only=0)

    out = pr.real_json(report, {}, profile=False, apps=0)
    assert out == {"profile": False, "apps": 0, "clusters": []}
