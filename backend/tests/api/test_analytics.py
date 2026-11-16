import uuid
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from teky.db.models import Application, Job, JobSourceRecord, OutreachDraft, ResumeVersion
from teky.domain.applications import ApplicationOutcome, ApplicationStatus, InterviewKind
from teky.domain.enums import ApplicationChannel, EntityType, JobSource
from teky.domain.outreach import OutreachKind, OutreachStatus
from teky.services.events import record_event
from teky.services.jobs import upsert_company
from teky.services.workflow import InterviewEmail, record_interview
from tests.factories import make_application, make_draft

pytestmark = pytest.mark.db

# Well before anything other tests create, so only the seeded rows fall in range.
MAY = {"start": "2025-05-01", "end": "2025-05-31"}


def at(day: int, hour: int = 12) -> datetime:
    return datetime(2025, 5, day, hour, tzinfo=UTC)


async def seeded_job(db: AsyncSession, source: JobSource, day: int) -> Job:
    company = await upsert_company(db, "Initech")
    unique = uuid.uuid4().hex
    job = Job(
        company_id=company.id,
        title="Software Engineer",
        apply_url=f"https://example.com/{unique}",
        dedupe_key=unique,
        created_at=at(day),
    )
    db.add(job)
    await db.flush()
    db.add(
        JobSourceRecord(
            job_id=job.id, source=source, external_id=unique, url=job.apply_url, seen_at=at(day)
        )
    )
    await db.flush()
    return job


async def seeded_app(
    db: AsyncSession,
    source: JobSource,
    status: ApplicationStatus,
    *,
    day: int,
    history: tuple[ApplicationStatus, ...] = (),
    resume: bool = True,
    submitted: datetime | None = None,
    outcome: ApplicationOutcome = ApplicationOutcome.NONE,
    outcome_at: datetime | None = None,
) -> Application:
    app = await make_application(db, await seeded_job(db, source, day), status, resume=True)
    version = await db.get_one(ResumeVersion, app.resume_version_id)
    # A version whose bullets kept the master's wording counts as the master resume.
    version.tailored = {"bullets": [{"fact_id": "exp.1", "rewritten": resume}]}
    app.created_at = at(day)
    app.submitted_at = submitted
    app.outcome = outcome
    app.outcome_at = outcome_at
    for to in history:
        record_event(db, EntityType.APPLICATION, app.id, "status_changed", {"to": to})
    await db.flush()
    return app


async def seeded_outreach(
    db: AsyncSession, kind: OutreachKind | None, sent: datetime, replied: datetime | None = None
) -> OutreachDraft:
    draft = await make_draft(db, status=OutreachStatus.REPLIED if replied else OutreachStatus.SENT)
    draft.kind = kind
    draft.sent_at = sent
    draft.replied_at = replied
    await db.flush()
    return draft


async def seed(db: AsyncSession) -> None:
    s = ApplicationStatus
    await seeded_app(
        db,
        JobSource.LINKEDIN,
        s.SUBMITTED,
        day=2,
        submitted=at(5),
        outcome=ApplicationOutcome.INTERVIEW,
        outcome_at=at(10),
    )
    await seeded_app(db, JobSource.GREENHOUSE, s.SUBMITTED, day=6, submitted=at(7), resume=False)
    await seeded_app(
        db,
        JobSource.GREENHOUSE,
        s.SUBMITTED,
        day=6,
        submitted=at(8),
        outcome=ApplicationOutcome.REJECTED,
        outcome_at=at(28),
    )
    await seeded_app(db, JobSource.HANDSHAKE, s.PENDING_REVIEW, day=13)
    # Tailoring failed after matching; only the history shows how far it got.
    await seeded_app(
        db, JobSource.LINKEDIN, s.NEEDS_HUMAN, day=20, history=(s.MATCHED, s.NEEDS_HUMAN)
    )
    # A job that was found but never became an application.
    await seeded_job(db, JobSource.INDEED, 21)

    await seeded_outreach(db, OutreachKind.RECRUITER_EMAIL, at(9), at(11))
    await seeded_outreach(db, OutreachKind.RECRUITER_EMAIL, at(12))
    await seeded_outreach(db, None, at(14))
    # Sent after the range, so it isn't counted.
    await seeded_outreach(db, OutreachKind.ALUMNI_EMAIL, at(1) + timedelta(days=40))


async def test_analytics_from_seeded_history(client: httpx.AsyncClient, db: AsyncSession) -> None:
    await seed(db)
    resp = await client.get("/api/analytics", params=MAY)
    assert resp.status_code == 200
    body = resp.json()

    assert body["kpis"] == {
        "jobs_discovered": 6,
        "applications": 5,
        "submitted": 3,
        "responses": 2,
        "interviews": 1,
        "offers": 0,
        "response_rate": 0.6667,
        "outreach_sent": 3,
        "outreach_replied": 1,
        "outreach_reply_rate": 0.3333,
    }
    assert [(s["stage"], s["count"]) for s in body["funnel"]] == [
        ("discovered", 6),
        ("matched", 5),
        ("tailored", 4),
        ("approved", 3),
        ("submitted", 3),
        ("response", 2),
    ]
    assert body["by_platform"] == [
        {"key": "greenhouse", "total": 2, "responded": 1, "rate": 0.5},
        {"key": "linkedin", "total": 1, "responded": 1, "rate": 1.0},
    ]
    assert body["by_resume"] == [
        {"key": "tailored", "total": 2, "responded": 2, "rate": 1.0},
        {"key": "master", "total": 1, "responded": 0, "rate": 0.0},
    ]
    assert body["by_outreach_kind"] == [
        {"key": "recruiter_email", "total": 2, "responded": 1, "rate": 0.5},
        {"key": "hand_written", "total": 1, "responded": 0, "rate": 0.0},
    ]

    timing = body["time_to_response"]
    assert timing["application_median_days"] == 12.5
    assert timing["outreach_median_days"] == 2.0
    assert {b["label"]: (b["applications"], b["outreach"]) for b in timing["buckets"]} == {
        "≤ 3 days": (0, 1),
        "4-7 days": (1, 0),
        "1-2 weeks": (0, 0),
        "2-4 weeks": (1, 0),
        "4+ weeks": (0, 0),
    }

    weeks = {w["week_start"]: w for w in body["weekly"]}
    # May 1st 2025 was a Thursday, so the first week starts in April.
    assert list(weeks) == ["2025-04-28", "2025-05-05", "2025-05-12", "2025-05-19", "2025-05-26"]
    assert weeks["2025-04-28"] | {"week_start": None} == {
        "week_start": None,
        "discovered": 1,
        "submitted": 0,
        "responses": 0,
        "outreach_sent": 0,
        "replies": 0,
    }
    # Every count opens to the applications it's made of.
    details = body["applications"]
    assert len(details) == 5
    assert sum("submitted" in a["stages"] for a in details) == 3
    assert sum("response" in a["stages"] for a in details) == 2
    for stage in body["funnel"][1:]:
        assert sum(stage["stage"] in a["stages"] for a in details) == stage["count"]
    [interviewing] = [a for a in details if a["outcome"] == "interview"]
    # Recorded by hand without its stage.
    assert [i["kind"] for i in interviewing["interviews"]] == ["unspecified"]
    assert {a["platform"] for a in details if "submitted" in a["stages"]} == {
        "greenhouse",
        "linkedin",
    }
    assert weeks["2025-05-05"]["submitted"] == 3
    assert weeks["2025-05-05"]["responses"] == 1
    assert weeks["2025-05-05"]["outreach_sent"] == 1
    assert weeks["2025-05-05"]["replies"] == 1
    assert weeks["2025-05-26"]["responses"] == 1
    assert sum(w["discovered"] for w in body["weekly"]) == 6


async def test_an_application_sent_outside_teky_counts_when_it_was_sent(
    client: httpx.AsyncClient, db: AsyncSession
) -> None:
    sent = datetime(2025, 6, 3, 9, tzinfo=UTC)
    job = await seeded_job(db, JobSource.MANUAL, day=1)
    db.add(
        Application(
            job_id=job.id,
            status=ApplicationStatus.SUBMITTED,
            channel=ApplicationChannel.OUTSIDE,
            submitted_at=sent,
            applied_at=sent,
            created_at=sent,
        )
    )
    await db.flush()

    body = (
        await client.get("/api/analytics", params={"start": "2025-06-01", "end": "2025-06-30"})
    ).json()

    assert (body["kpis"]["applications"], body["kpis"]["submitted"]) == (1, 1)
    assert body["by_resume"] == [{"key": "outside", "total": 1, "responded": 0, "rate": 0.0}]


async def test_an_uploaded_resume_sent_as_it_is_counts_as_its_own(
    client: httpx.AsyncClient, db: AsyncSession
) -> None:
    app = await make_application(
        db, await seeded_job(db, JobSource.GREENHOUSE, 2), ApplicationStatus.SUBMITTED
    )
    version = await db.get_one(ResumeVersion, app.resume_version_id)
    version.original = True
    app.created_at = at(2)
    app.submitted_at = at(3)
    await db.flush()

    body = (await client.get("/api/analytics", params=MAY)).json()

    assert body["by_resume"] == [{"key": "as_is", "total": 1, "responded": 0, "rate": 0.0}]


async def test_practice_applications_stay_out_of_analytics(
    client: httpx.AsyncClient, db: AsyncSession
) -> None:
    app = await seeded_app(db, JobSource.GREENHOUSE, ApplicationStatus.PENDING_REVIEW, day=13)
    app.practice = True
    await db.flush()

    body = (await client.get("/api/analytics", params=MAY)).json()
    assert body["kpis"]["applications"] == 0
    assert body["applications"] == []


async def test_analytics_for_an_empty_range(client: httpx.AsyncClient) -> None:
    resp = await client.get("/api/analytics", params={"start": "2020-01-06", "end": "2020-01-19"})
    body = resp.json()
    assert body["kpis"]["submitted"] == 0
    assert body["kpis"]["response_rate"] is None
    assert body["by_platform"] == []
    assert body["time_to_response"]["application_median_days"] is None
    assert [w["week_start"] for w in body["weekly"]] == ["2020-01-06", "2020-01-13"]
    assert all(stage["count"] == 0 for stage in body["funnel"])


async def test_analytics_defaults_to_the_last_ninety_days(client: httpx.AsyncClient) -> None:
    body = (await client.get("/api/analytics")).json()
    today = datetime.now(UTC).date()
    assert body["end"] == today.isoformat()
    assert body["start"] == (today - timedelta(days=89)).isoformat()


@pytest.mark.parametrize(
    "params",
    [{"start": "2025-06-01", "end": "2025-05-01"}, {"start": "2020-01-01", "end": "2025-01-01"}],
)
async def test_analytics_rejects_bad_ranges(
    client: httpx.AsyncClient, params: dict[str, str]
) -> None:
    resp = await client.get("/api/analytics", params=params)
    assert resp.status_code == 422


async def test_interview_stages_carry_their_emails(
    client: httpx.AsyncClient, db: AsyncSession
) -> None:
    app = await make_application(db, status=ApplicationStatus.SUBMITTED)
    app.submitted_at = datetime(2025, 5, 2, tzinfo=UTC)
    app.created_at = datetime(2025, 5, 1, tzinfo=UTC)
    await db.flush()
    sent = datetime(2025, 5, 3, tzinfo=UTC)
    email = InterviewEmail(gmail_id="18c2f0a", subject="Coding Assessment", sender="t@example.com")
    await record_interview(db, app, InterviewKind.ONLINE_ASSESSMENT, at=sent, email=email)
    await record_interview(db, app, InterviewKind.PHONE_SCREEN, at=sent + timedelta(days=5))

    body = (await client.get("/api/analytics", params=MAY)).json()

    assert body["kpis"]["interviews"] == 1
    assert body["kpis"]["response_rate"] == 1.0
    [detail] = body["applications"]
    assert [(i["kind"], i["gmail_id"], i["subject"]) for i in detail["interviews"]] == [
        ("online_assessment", "18c2f0a", "Coding Assessment"),
        ("phone_screen", None, None),
    ]
