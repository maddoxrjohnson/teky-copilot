import json
import os
import re
import uuid
from datetime import UTC, datetime
from pathlib import Path

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from teky.apply.adapters import POSTING_CLOSED, adapter_for
from teky.apply.adapters.ibm import CODE_MISSING, GOOGLE_SIGN_IN
from teky.apply.adapters.icims import ICIMS_SIGN_IN
from teky.apply.adapters.workday_account import ALREADY_APPLIED, SIGN_IN_FAILED, VERIFY_EMAIL
from teky.db.models import Event, PreparedForm
from teky.domain.applications import ApplicationStatus
from teky.domain.enums import AtsProvider, EntityType
from teky.services import practice_report as pr
from teky.services.applying import NO_COMPANY_LINK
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
        ("page", GOOGLE_SIGN_IN, "", Kind.POLICY),
        ("page", CODE_MISSING, "", Kind.POLICY),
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
    ats: str, *stops: RawStop, tried: bool = True, filled: bool = False, fill: str = ""
) -> PracticeApp:
    return PracticeApp(uuid.uuid4(), ats, tried, filled, stops, fill)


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
        RawStop("required_unanswered", "Q7: no answer", "Disability status"),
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
