import statistics
import uuid
from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, time, timedelta
from typing import Any

from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import distinct_on
from sqlalchemy.ext.asyncio import AsyncSession

from teky.db.models import (
    Application,
    Company,
    Event,
    Job,
    JobSourceRecord,
    OutreachDraft,
    ResumeVersion,
    holds_job,
)
from teky.domain.applications import ApplicationOutcome, ApplicationStatus, InterviewKind
from teky.domain.enums import ApplicationChannel, EntityType
from teky.services.workflow import INTERVIEW_EVENT

S = ApplicationStatus
SUBMITTED = frozenset({S.SUBMITTED, S.WITHDRAWN})
# A stage counts as reached once the application has been in any of these statuses.
STAGES: list[tuple[str, frozenset[ApplicationStatus]]] = [
    ("matched", SUBMITTED | {S.MATCHED, S.TAILORED, S.PENDING_REVIEW, S.APPROVED, S.SUBMITTING}),
    ("tailored", SUBMITTED | {S.TAILORED, S.PENDING_REVIEW, S.APPROVED, S.SUBMITTING}),
    ("approved", SUBMITTED | {S.APPROVED, S.SUBMITTING}),
]
# Upper bounds in days; the last bucket takes everything slower.
UNSPECIFIED = "unspecified"
OLD_INTERVIEW_EVENT = "interview_from_email"
RESPONSE_BUCKETS = [("≤ 3 days", 3), ("4-7 days", 7), ("1-2 weeks", 14), ("2-4 weeks", 28)]
SLOWEST_BUCKET = "4+ weeks"


class FunnelStage(BaseModel):
    stage: str
    count: int


class RateRow(BaseModel):
    key: str
    total: int
    responded: int
    rate: float | None


class ResponseBucket(BaseModel):
    label: str
    applications: int
    outreach: int


class TimeToResponse(BaseModel):
    application_median_days: float | None
    outreach_median_days: float | None
    buckets: list[ResponseBucket]


class WeekActivity(BaseModel):
    week_start: date
    discovered: int
    submitted: int
    responses: int
    outreach_sent: int
    replies: int


class Kpis(BaseModel):
    jobs_discovered: int
    applications: int
    submitted: int
    responses: int
    interviews: int
    offers: int
    response_rate: float | None
    outreach_sent: int
    outreach_replied: int
    outreach_reply_rate: float | None


class InterviewStage(BaseModel):
    # An InterviewKind, or "unspecified" for an interview recorded without its stage.
    kind: str
    at: datetime | None
    subject: str | None = None
    gmail_id: str | None = None


class ApplicationDetail(BaseModel):
    """One application behind the numbers, so each count can be opened to what it's made of."""

    id: uuid.UUID
    title: str
    company: str
    platform: str
    resume: str
    # The funnel stages it reached, by the names `funnel` uses.
    stages: list[str]
    submitted_at: datetime | None
    outcome: ApplicationOutcome
    outcome_at: datetime | None
    interviews: list[InterviewStage]


class Analytics(BaseModel):
    start: date
    end: date
    kpis: Kpis
    funnel: list[FunnelStage]
    by_platform: list[RateRow]
    by_resume: list[RateRow]
    by_outreach_kind: list[RateRow]
    time_to_response: TimeToResponse
    weekly: list[WeekActivity]
    applications: list[ApplicationDetail]


@dataclass(slots=True)
class _App:
    id: uuid.UUID
    title: str
    company: str
    status: ApplicationStatus
    platform: str
    resume: str
    outcome: ApplicationOutcome
    outcome_at: datetime | None
    submitted_at: datetime | None
    reached: set[ApplicationStatus] = field(default_factory=set)
    interviews: list[InterviewStage] = field(default_factory=list)

    def reached_stage(self, statuses: frozenset[ApplicationStatus]) -> bool:
        return bool(self.reached & statuses)

    @property
    def submitted(self) -> bool:
        return self.submitted_at is not None or self.reached_stage(SUBMITTED)

    @property
    def responded(self) -> bool:
        return self.outcome is not ApplicationOutcome.NONE


@dataclass(slots=True)
class _Sent:
    kind: str
    sent_at: datetime
    replied_at: datetime | None


async def build_analytics(session: AsyncSession, start: date, end: date) -> Analytics:
    """Everything that happened from `start` through `end` (UTC days, both included).

    Applications are counted by when they were created and outreach by when it was sent, so a
    response that arrives later still lands on the cohort it belongs to.
    """
    since = datetime.combine(start, time.min, UTC)
    until = datetime.combine(end + timedelta(days=1), time.min, UTC)
    apps = await _applications(session, since, until)
    sent = await _outreach(session, since, until)
    discovered = list(
        await session.scalars(
            select(Job.created_at).where(Job.created_at >= since, Job.created_at < until)
        )
    )
    submitted = [a for a in apps if a.submitted]
    responded = [a for a in submitted if a.responded]
    replied = [s for s in sent if s.replied_at is not None]

    funnel = [FunnelStage(stage="discovered", count=len(discovered))]
    funnel += [
        FunnelStage(stage=name, count=sum(a.reached_stage(statuses) for a in apps))
        for name, statuses in STAGES
    ]
    funnel += [
        FunnelStage(stage="submitted", count=len(submitted)),
        FunnelStage(stage="response", count=len(responded)),
    ]
    outcomes = [a.outcome for a in responded]
    return Analytics(
        start=start,
        end=end,
        kpis=Kpis(
            jobs_discovered=len(discovered),
            applications=len(apps),
            submitted=len(submitted),
            responses=len(responded),
            interviews=outcomes.count(ApplicationOutcome.INTERVIEW),
            offers=outcomes.count(ApplicationOutcome.OFFER),
            response_rate=_rate(len(responded), len(submitted)),
            outreach_sent=len(sent),
            outreach_replied=len(replied),
            outreach_reply_rate=_rate(len(replied), len(sent)),
        ),
        funnel=funnel,
        by_platform=_rates((a.platform, a.responded) for a in submitted),
        by_resume=_rates((a.resume, a.responded) for a in submitted),
        by_outreach_kind=_rates((s.kind, s.replied_at is not None) for s in sent),
        time_to_response=_time_to_response(responded, replied),
        weekly=_weekly(start, end, discovered, submitted, sent),
        applications=[_detail(a) for a in apps],
    )


def _detail(app: _App) -> ApplicationDetail:
    stages = [name for name, statuses in STAGES if app.reached_stage(statuses)]
    stages += ["submitted"] * app.submitted + ["response"] * (app.submitted and app.responded)
    interviews = app.interviews
    if not interviews and app.outcome is ApplicationOutcome.INTERVIEW:
        interviews = [InterviewStage(kind=UNSPECIFIED, at=app.outcome_at)]
    return ApplicationDetail(
        id=app.id,
        title=app.title,
        company=app.company,
        platform=app.platform,
        resume=app.resume,
        stages=stages,
        submitted_at=app.submitted_at,
        outcome=app.outcome,
        outcome_at=app.outcome_at,
        interviews=sorted(interviews, key=lambda i: i.at or datetime.min.replace(tzinfo=UTC)),
    )


async def _applications(session: AsyncSession, since: datetime, until: datetime) -> list[_App]:
    # Where the job was first seen is the platform that brought it in.
    first_source = (
        select(JobSourceRecord.job_id, JobSourceRecord.source)
        .ext(distinct_on(JobSourceRecord.job_id))
        .order_by(JobSourceRecord.job_id, JobSourceRecord.seen_at, JobSourceRecord.id)
        .subquery()
    )
    rows = await session.execute(
        select(
            Application,
            Job.title,
            Company.name,
            first_source.c.source,
            ResumeVersion.tailored,
            ResumeVersion.original,
        )
        .join(Job, Job.id == Application.job_id)
        .join(Company, Company.id == Job.company_id)
        .outerjoin(first_source, first_source.c.job_id == Application.job_id)
        .outerjoin(ResumeVersion, ResumeVersion.id == Application.resume_version_id)
        # One withdrawn for want of a description never got near the company.
        .where(
            Application.created_at >= since,
            Application.created_at < until,
            holds_job(),
            Application.practice.is_(False),
        )
    )
    apps = {
        app.id: _App(
            id=app.id,
            title=title,
            company=company,
            status=app.status,
            platform=source or "unknown",
            resume=_resume(app, snapshot, original=bool(original)),
            outcome=app.outcome,
            outcome_at=app.outcome_at,
            submitted_at=app.submitted_at,
            reached={app.status},
        )
        for app, title, company, source, snapshot, original in rows
    }
    if not apps:
        return []
    moves = await session.execute(
        select(Event.entity_id, Event.payload["to"].astext).where(
            Event.entity_type == EntityType.APPLICATION,
            Event.kind == "status_changed",
            Event.entity_id.in_(apps),
        )
    )
    for app_id, to in moves:
        if to in S:
            apps[app_id].reached.add(S(to))
    stages = await session.execute(
        select(Event.entity_id, Event.kind, Event.payload, Event.created_at).where(
            Event.entity_type == EntityType.APPLICATION,
            Event.kind.in_((INTERVIEW_EVENT, OLD_INTERVIEW_EVENT)),
            Event.entity_id.in_(apps),
        )
    )
    for app_id, kind, payload, created_at in stages:
        apps[app_id].interviews.append(_stage(kind, payload, created_at))
    return list(apps.values())


def _stage(kind: str, payload: dict[str, Any], created_at: datetime) -> InterviewStage:
    # Before stages had kinds, an interview from an email was only noted, with its email.
    stage = payload.get("kind") if kind == INTERVIEW_EVENT else InterviewKind.OTHER
    at = payload.get("at")
    return InterviewStage(
        kind=str(stage or UNSPECIFIED),
        at=datetime.fromisoformat(at) if at else created_at,
        subject=payload.get("subject"),
        gmail_id=payload.get("gmail_id"),
    )


def _resume(app: Application, snapshot: dict[str, Any] | None, *, original: bool) -> str:
    if app.channel is ApplicationChannel.OUTSIDE:
        return "outside"
    if original:
        return "as_is"
    return "tailored" if _rewrote(snapshot) else "master"


def _rewrote(snapshot: dict[str, Any] | None) -> bool:
    # Every submitted application has a resume version, but one whose bullets all kept the
    # master's wording is the master resume in a new order, not a tailored one.
    bullets = (snapshot or {}).get("bullets", [])
    return any(bullet.get("rewritten") for bullet in bullets)


async def _outreach(session: AsyncSession, since: datetime, until: datetime) -> list[_Sent]:
    rows = await session.execute(
        select(OutreachDraft.kind, OutreachDraft.sent_at, OutreachDraft.replied_at).where(
            OutreachDraft.sent_at >= since, OutreachDraft.sent_at < until
        )
    )
    return [
        _Sent(kind=kind or "hand_written", sent_at=sent_at, replied_at=replied_at)
        for kind, sent_at, replied_at in rows
        if sent_at is not None
    ]


def _rate(part: int, whole: int) -> float | None:
    return round(part / whole, 4) if whole else None


def _rates(pairs: Iterable[tuple[str, bool]]) -> list[RateRow]:
    totals: defaultdict[str, list[int]] = defaultdict(lambda: [0, 0])
    for key, responded in pairs:
        totals[key][0] += 1
        totals[key][1] += responded
    rows = [
        RateRow(key=key, total=total, responded=hits, rate=_rate(hits, total))
        for key, (total, hits) in totals.items()
    ]
    return sorted(rows, key=lambda row: (-row.total, row.key))


def _days(start: datetime, end: datetime) -> float:
    return max((end - start).total_seconds(), 0.0) / 86_400


def _median(values: list[float]) -> float | None:
    return round(statistics.median(values), 1) if values else None


def _bucket(days: float) -> str:
    return next((label for label, limit in RESPONSE_BUCKETS if days <= limit), SLOWEST_BUCKET)


def _time_to_response(responded: list[_App], replied: list[_Sent]) -> TimeToResponse:
    app_days = [
        _days(a.submitted_at, a.outcome_at) for a in responded if a.submitted_at and a.outcome_at
    ]
    reply_days = [_days(s.sent_at, s.replied_at) for s in replied if s.replied_at]
    labels = [label for label, _ in RESPONSE_BUCKETS] + [SLOWEST_BUCKET]
    app_buckets = [_bucket(d) for d in app_days]
    reply_buckets = [_bucket(d) for d in reply_days]
    return TimeToResponse(
        application_median_days=_median(app_days),
        outreach_median_days=_median(reply_days),
        buckets=[
            ResponseBucket(
                label=label,
                applications=app_buckets.count(label),
                outreach=reply_buckets.count(label),
            )
            for label in labels
        ],
    )


def _monday(day: date) -> date:
    return day - timedelta(days=day.weekday())


def _weekly(
    start: date,
    end: date,
    discovered: list[datetime],
    submitted: list[_App],
    sent: list[_Sent],
) -> list[WeekActivity]:
    counts: defaultdict[date, defaultdict[str, int]] = defaultdict(lambda: defaultdict(int))

    def tally(stamp: datetime | None, what: str) -> None:
        if stamp is not None:
            counts[_monday(stamp.astimezone(UTC).date())][what] += 1

    for stamp in discovered:
        tally(stamp, "discovered")
    for app in submitted:
        tally(app.submitted_at, "submitted")
        tally(app.outcome_at, "responses")
    for message in sent:
        tally(message.sent_at, "outreach_sent")
        tally(message.replied_at, "replies")

    weeks = []
    week = _monday(start)
    while week <= end:
        seen = counts[week]
        weeks.append(
            WeekActivity(
                week_start=week,
                discovered=seen["discovered"],
                submitted=seen["submitted"],
                responses=seen["responses"],
                outreach_sent=seen["outreach_sent"],
                replies=seen["replies"],
            )
        )
        week += timedelta(days=7)
    return weeks
