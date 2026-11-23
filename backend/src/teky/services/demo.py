"""Fictional data for trying the dashboard without a mailbox, an LLM or a real job search."""

import asyncio
import shutil
import struct
import zlib
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path

from pypdf import PdfWriter
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from teky.apply.adapters.base import FieldFill
from teky.apply.escalation import Reason
from teky.apply.form import FormField
from teky.apply.sheet import Answer, FileRef, Unanswered
from teky.config import Settings
from teky.db.models import (
    Application,
    Company,
    Contact,
    Job,
    OAuthCredential,
    OutreachDraft,
    PreparedForm,
    ResumeVersion,
    ReviewItem,
)
from teky.domain.applications import ApplicationOutcome, ApplicationStatus
from teky.domain.enums import (
    ApplicationChannel,
    AtsProvider,
    ContactKind,
    EmailStatus,
    EntityType,
    JobSource,
    OutreachChannel,
    RatingSource,
    RatingVerdict,
    ReviewStatus,
    Workplace,
)
from teky.domain.jobs import JobPosting, normalize_company_name
from teky.domain.outreach import OutreachKind, OutreachStatus, channel_for
from teky.resume.compiler import CompileError, Compiler
from teky.resume.fit import FitResult
from teky.resume.models import (
    MasterResume,
    TailoredBullet,
    TailoredEntry,
    TailoredResume,
    load_master,
)
from teky.resume.pdf import extract_text, missing_bullets
from teky.resume.render import render
from teky.resume.structure import Violation, ViolationKind
from teky.resume.tailor import JobRequirements, TailorResult
from teky.services.applying import Blocker
from teky.services.events import record_event
from teky.services.ingestion import IngestionCounts, IngestionReport, RunStatus
from teky.services.jobs import upsert_company, upsert_job_from_source
from teky.services.ratings import save_rating
from teky.services.tailoring import store_resume
from teky.services.workflow import (
    create_application,
    record_outcome,
    resolve_review,
    transition_application,
    transition_outreach,
)

# Seeding is skipped once this company exists, so running it again changes nothing.
MARKER_COMPANY = "Halcyon Robotics"


class DemoRefused(Exception):
    pass


# Databases named like this are made to be thrown away (`teky demo`, the e2e suite, the tests).
SCRATCH_SUFFIXES = ("_demo", "_e2e", "_test")


@dataclass(frozen=True, slots=True)
class _Listing:
    company: str
    title: str
    source: JobSource
    fit_score: float
    location: str
    workplace: Workplace = Workplace.UNKNOWN
    ats_provider: AtsProvider | None = None
    days_ago: int = 1
    closed: bool = False
    also_seen_on: list[JobSource] = field(default_factory=list)
    # False for a job known only from an alert email, which waits for the user's description.
    described: bool = True


_DESCRIPTION = """\
{title} at {company}

You'll build and run the backend services behind our product: Python and Go services on \
PostgreSQL, Redis and Kafka, shipped through Kubernetes. We care about tests, observability \
and small, frequent releases.

What you'll need:
- A CS degree or equivalent experience, graduating by summer 2026
- Experience with Python or Go and SQL
- Some exposure to distributed systems, Docker and CI

Nice to have: OpenTelemetry, Grafana, k6, Rust.
"""

LISTINGS = [
    _Listing(
        MARKER_COMPANY,
        "Backend Engineer, New Grad",
        JobSource.GREENHOUSE,
        0.91,
        "Pittsburgh, PA",
        Workplace.HYBRID,
        AtsProvider.GREENHOUSE,
        also_seen_on=[JobSource.LINKEDIN],
    ),
    _Listing(
        "Brightwater Analytics",
        "Software Engineer I, Data Platform",
        JobSource.LEVER,
        0.84,
        "Remote, US",
        Workplace.REMOTE,
        AtsProvider.LEVER,
        days_ago=2,
    ),
    _Listing(
        "Pinecrest Logistics",
        "Platform Engineer (Entry Level)",
        JobSource.ASHBY,
        0.78,
        "Columbus, OH",
        Workplace.ONSITE,
        AtsProvider.ASHBY,
        days_ago=6,
        also_seen_on=[JobSource.INDEED],
    ),
    _Listing(
        "Copperleaf Health",
        "Junior Python Developer",
        JobSource.HANDSHAKE,
        0.72,
        "Cleveland, OH",
        Workplace.HYBRID,
        days_ago=3,
    ),
    _Listing(
        "Lumenfield Energy",
        "Site Reliability Engineer I",
        JobSource.INDEED,
        0.66,
        "Denver, CO",
        Workplace.ONSITE,
        days_ago=4,
    ),
    _Listing(
        "Northgate Fintech",
        "Associate Software Engineer",
        JobSource.HIRINGCAFE,
        0.58,
        "New York, NY",
        Workplace.HYBRID,
        days_ago=9,
    ),
    _Listing(
        "Orchard Labs",
        "Senior Staff Engineer, Infrastructure",
        JobSource.LINKEDIN,
        0.21,
        "San Francisco, CA",
        Workplace.ONSITE,
        days_ago=12,
        closed=True,
    ),
    _Listing(
        "Fernhollow Robotics",
        "Software Engineer, New Grad",
        JobSource.LINKEDIN,
        0.74,
        "Pittsburgh, PA",
        Workplace.HYBRID,
        described=False,
    ),
]

_REQUIREMENTS = JobRequirements(
    must_have=["Python", "Go", "SQL", "PostgreSQL", "distributed systems", "Docker"],
    nice_to_have=["OpenTelemetry", "Grafana", "k6", "Rust"],
    responsibilities=["Build and run backend services", "Improve observability"],
    seniority="new_grad",
    keywords=["Python", "Go", "PostgreSQL", "Kafka", "Kubernetes"],
)

# Entries and bullets by rank, as the tailoring LLM would return them for the Halcyon job.
_LAYOUT = {
    "cobalt": ["exp.cobalt.1", "exp.cobalt.2", "exp.cobalt.5", "exp.cobalt.3"],
    "meridian": ["exp.meridian.2", "exp.meridian.1", "exp.meridian.3"],
    "tinykv": ["proj.tinykv.2", "proj.tinykv.1"],
    "courseq": ["proj.courseq.1"],
}
_REWRITES = {
    "exp.cobalt.1": (
        "Built a Go rate-limiting service backed by Redis that enforces per-tenant quotas "
        "across 40+ internal APIs, cutting noisy-neighbor incidents by 70%"
    ),
    "exp.meridian.2": (
        "Cut patient search page load time from 4.1 s to 0.6 s by tuning slow PostgreSQL "
        "queries with composite indexes and query rewrites"
    ),
}
# The rewrite the verifier turned down; the fact's own text went on the page instead.
_REVERTED_FACT = "exp.cobalt.2"
_REVERTED = Violation(
    fact_id=_REVERTED_FACT,
    kind=ViolationKind.UNSUPPORTED,
    detail="ownership: the rewrite says the candidate led the migration, the fact only that "
    "they replaced the cron job",
)
# Cut from the bottom of the ranking by the one-page fit.
_DROPPED_FACTS = ["exp.meridian.3", "exp.cobalt.3"]
_DROPPED_ENTRIES = ["courseq"]


def _demo_master(settings: Settings) -> MasterResume:
    # The dashboard diffs versions against the served master, so seed against that same file.
    if not settings.resume_path.is_file():
        raise DemoRefused(f"no master resume at {settings.resume_path}")
    master = load_master(settings.resume_path)
    wanted = {fact_id for fact_ids in _LAYOUT.values() for fact_id in fact_ids}
    if not wanted <= master.facts.keys():
        raise DemoRefused(
            "the demo data is written for resume/example.yaml; "
            "set TEKY_RESUME_PATH to it before seeding"
        )
    return master


async def seed_demo(session: AsyncSession, settings: Settings) -> bool:
    """Return False when the demo data is already there."""
    if settings.env == "prod":
        raise DemoRefused("refusing to seed demo data into a prod database")
    # The seed holds an approved, scheduled email; next to a connected Gmail it would go out.
    if not settings.demo:
        raise DemoRefused("seed-demo only runs with TEKY_DEMO=1; `teky demo` sets that up")
    # TEKY_DEMO is one variable away from a real .env, so check the database itself too.
    database = await session.scalar(text("select current_database()")) or ""
    if not database.endswith(SCRATCH_SUFFIXES) and await session.scalar(
        select(OAuthCredential.id).limit(1)
    ):
        raise DemoRefused(
            f"refusing to seed demo data into {database!r}: it has a connected mailbox. "
            "Use a database whose name ends in _demo, or run `teky demo`"
        )
    marker = normalize_company_name(MARKER_COMPANY)
    if await session.scalar(select(Company.id).where(Company.normalized_name == marker)):
        return False

    master = _demo_master(settings)
    jobs = [await _job(session, listing) for listing in LISTINGS]
    halcyon, brightwater, pinecrest, copperleaf, _, northgate, *_ = jobs

    in_review = await _apply(session, halcyon)
    await _tailor(session, in_review, master, settings, tailored=True)
    await transition_application(session, in_review, ApplicationStatus.PENDING_REVIEW)
    await _prepare_halcyon(session, in_review, settings)

    stuck = await _apply(session, brightwater)
    reason = "Lever asks whether you need visa sponsorship, and profile.yaml doesn't say"
    await transition_application(session, stuck, ApplicationStatus.NEEDS_HUMAN, reason=reason)
    await _prepare_brightwater(session, stuck, settings)

    submitted = await _apply(session, pinecrest)
    await _tailor(session, submitted, master, settings, tailored=False)
    await transition_application(session, submitted, ApplicationStatus.PENDING_REVIEW)
    review = await session.scalar(
        select(ReviewItem).where(
            ReviewItem.subject_id == submitted.id, ReviewItem.status == ReviewStatus.PENDING
        )
    )
    assert review is not None
    await resolve_review(session, review, ReviewStatus.APPROVED, notes="Looks good, send it")
    await transition_application(session, submitted, ApplicationStatus.SUBMITTING)
    await transition_application(session, submitted, ApplicationStatus.SUBMITTED)

    # Handshake-only, so it waits for the user to fill it in with the browser extension.
    copilot = await _apply(session, copperleaf, ApplicationChannel.COPILOT)
    await _tailor(session, copilot, master, settings, tailored=False)
    await transition_application(session, copilot, ApplicationStatus.PENDING_REVIEW)
    review = await session.scalar(
        select(ReviewItem).where(
            ReviewItem.subject_id == copilot.id, ReviewItem.status == ReviewStatus.PENDING
        )
    )
    assert review is not None
    await resolve_review(session, review, ReviewStatus.APPROVED)
    passed = await _apply(session, northgate, matched=False)
    await transition_application(
        session,
        passed,
        ApplicationStatus.REJECTED,
        reason="not interested in fintech",
        actor="human",
    )

    # The worker would otherwise find people and draft for these on its next sweep.
    submitted.outreach_suggested_at = copilot.outreach_suggested_at = datetime.now(UTC)
    await _seed_outreach(session, halcyon, in_review, pinecrest, submitted)
    await _seed_history(session, master, settings)

    _record_ingest_run(session)
    await session.flush()
    return True


# A couple of months of applications that already went in, so the analytics page has a story:
# most found through alerts and sent through the company's own ATS, tailored ones doing better.
# (company, title, found on, applied through, days ago, tailored, outcome, days to hear back)
# fmt: off
HISTORY = [
    ("Saltmarsh Software", "Software Engineer, New Grad", "linkedin", "greenhouse", 54, True,
     "interview", 6),
    ("Kestrel Mapping", "Backend Engineer I", "linkedin", "lever", 50, False, "rejected", 12),
    ("Bramble Health", "Associate Software Engineer", "handshake", "greenhouse", 46, True,
     "none", 0),
    ("Tidewater Systems", "Platform Engineer, Early Career", "linkedin", "ashby", 41, True,
     "rejected", 3),
    ("Foxglove Data", "Data Engineer I", "indeed", "greenhouse", 37, False, "none", 0),
    ("Ironwood Games", "Software Engineer, Tools", "greenhouse", "greenhouse", 33, True,
     "interview", 9),
    ("Marlow Freight", "Backend Developer", "linkedin", "lever", 28, False, "none", 0),
    ("Quarry Labs", "Software Engineer I, Infrastructure", "handshake", "ashby", 24, True,
     "offer", 15),
    ("Wrenfield Bank", "Junior Software Engineer", "indeed", "greenhouse", 19, False,
     "rejected", 20),
    ("Sablecrest Media", "Backend Engineer, New Grad", "linkedin", "lever", 15, True, "none", 0),
    ("Lanternfish AI", "Software Engineer, ML Platform", "lever", "lever", 11, True,
     "interview", 4),
    ("Juniper Civic", "Software Engineer I", "linkedin", "greenhouse", 6, False, "none", 0),
]
# (company, contact, title, kind, days after applying it went out, days to a reply)
HISTORY_OUTREACH = [
    ("Saltmarsh Software", "Grace Liu", "University Recruiter", "recruiter_email", 1, 2),
    ("Tidewater Systems", "Owen Pratt", "Engineering Manager", "hiring_manager_email", 2, None),
    ("Ironwood Games", "Maya Chen", "Software Engineer", "alumni_email", 1, 1),
    ("Quarry Labs", "Theo Brandt", "Technical Recruiter", "recruiter_email", 2, 5),
    ("Sablecrest Media", "Ines Moreau", "Engineering Manager", "hiring_manager_email", 1, None),
]
# fmt: on


async def _seed_history(session: AsyncSession, master: MasterResume, settings: Settings) -> None:
    now = datetime.now(UTC)
    applied: dict[str, tuple[Job, Application]] = {}
    for company, title, source, ats, days_ago, tailored, outcome, heard_after in HISTORY:
        listing = _Listing(
            company,
            title,
            JobSource(source),
            0.8,
            "Remote, US",
            Workplace.REMOTE,
            AtsProvider(ats),
            days_ago,
            closed=True,
        )
        job = await _job(session, listing)
        app = await _apply(session, job)
        # Same LaTeX as the Halcyon or Pinecrest resume, so the compile cache answers it.
        await _tailor(session, app, master, settings, tailored=tailored)
        await transition_application(session, app, ApplicationStatus.PENDING_REVIEW)
        review = await session.scalar(
            select(ReviewItem).where(
                ReviewItem.subject_id == app.id, ReviewItem.status == ReviewStatus.PENDING
            )
        )
        assert review is not None
        await resolve_review(session, review, ReviewStatus.APPROVED)
        await transition_application(session, app, ApplicationStatus.SUBMITTING)
        await transition_application(session, app, ApplicationStatus.SUBMITTED)
        submitted_at = now - timedelta(days=days_ago - 1, hours=3)
        if outcome != ApplicationOutcome.NONE:
            await record_outcome(session, app, ApplicationOutcome(outcome), note="demo history")
            app.outcome_at = submitted_at + timedelta(days=heard_after)
        job.created_at = now - timedelta(days=days_ago)
        app.created_at = app.applied_at = app.submitted_at = submitted_at
        await save_rating(
            session,
            job.id,
            verdict=RatingVerdict.YES,
            reason=None,
            source=RatingSource.APPLIED,
            now=submitted_at,
        )
        app.outreach_suggested_at = submitted_at
        applied[company] = (job, app)

    for company, name, title, kind_name, after, reply_days in HISTORY_OUTREACH:
        kind = OutreachKind(kind_name)
        job, app = applied[company]
        assert app.submitted_at is not None
        domain = normalize_company_name(company).replace(" ", "")
        contact = await _contact(
            session,
            job,
            name,
            title,
            kind=_CONTACT_KIND[kind],
            email=f"{name.split()[0].lower()}@{domain}.example",
            email_status=EmailStatus.VERIFIED,
            email_confidence=0.9,
            source="team_page",
        )
        draft = await _draft(
            session,
            contact,
            app,
            kind=kind,
            subject=f"{job.title} application",
            body=f"Hi {name.split()[0]},\n\nI applied for the {job.title} role and would love "
            "to hear how the team works. Would you have 15 minutes this week?\n\nThanks,\nJordan",
        )
        sent_at = app.submitted_at + timedelta(days=after)
        await _sent(session, draft, sent_at, f"demo-thread-{domain}")
        if reply_days is not None:
            draft.replied_at = contact.replied_at = sent_at + timedelta(days=reply_days)
            await transition_outreach(session, draft, OutreachStatus.REPLIED)


_CONTACT_KIND = {
    OutreachKind.RECRUITER_EMAIL: ContactKind.RECRUITER,
    OutreachKind.HIRING_MANAGER_EMAIL: ContactKind.HIRING_MANAGER,
    OutreachKind.ALUMNI_EMAIL: ContactKind.ALUMNI,
}


async def _job(session: AsyncSession, listing: _Listing) -> Job:
    slug = normalize_company_name(listing.company).replace(" ", "")
    external_id = f"demo-{slug}"
    ats_job_id = f"{slug}-1001" if listing.ats_provider else None
    apply_url = (
        f"https://jobs.example.com/{slug}/{ats_job_id}"
        if ats_job_id
        else f"https://{listing.source}.example.com/jobs/{external_id}"
    )
    if listing.ats_provider:
        await upsert_company(
            session, listing.company, ats_provider=listing.ats_provider, ats_slug=slug
        )
    posted_at = datetime.now(UTC) - timedelta(days=listing.days_ago)
    job: Job | None = None
    for source in [listing.source, *listing.also_seen_on]:
        job = await upsert_job_from_source(
            session,
            JobPosting(
                company_name=listing.company,
                title=listing.title,
                apply_url=apply_url,
                source=source,
                external_id=f"{external_id}-{source}",
                url=f"https://{source}.example.com/jobs/{external_id}",
                location=listing.location,
                workplace=listing.workplace,
                description=(
                    _DESCRIPTION.format(title=listing.title, company=listing.company)
                    if listing.described
                    else None
                ),
                ats_provider=listing.ats_provider,
                ats_job_id=ats_job_id,
                posted_at=posted_at,
                raw={"demo": True},
            ),
        )
    assert job is not None
    job.fit_score = listing.fit_score
    job.fit_provisional = not listing.described
    if listing.closed:
        job.closed_at = datetime.now(UTC)
    return job


async def _apply(
    session: AsyncSession,
    job: Job,
    channel: ApplicationChannel = ApplicationChannel.ATS,
    *,
    matched: bool = True,
) -> Application:
    app = await create_application(session, job, channel)
    assert app is not None
    if matched:
        await transition_application(session, app, ApplicationStatus.MATCHED)
    return app


async def _tailor(
    session: AsyncSession,
    app: Application,
    master: MasterResume,
    settings: Settings,
    *,
    tailored: bool,
) -> None:
    """Without tailored, the facts go on the page as written, with nothing cut."""
    rewrites = _REWRITES if tailored else {}
    ranked = TailoredResume(
        job_id=app.job_id,
        entries=[
            TailoredEntry(
                entry_id=entry_id,
                bullets=[
                    TailoredBullet(
                        fact_id=fact_id, text=rewrites.get(fact_id, master.facts[fact_id].text)
                    )
                    for fact_id in fact_ids
                ],
            )
            for entry_id, fact_ids in _LAYOUT.items()
        ],
        skills=master.skills,
    )
    dropped_facts = _DROPPED_FACTS if tailored else []
    dropped_entries = _DROPPED_ENTRIES if tailored else []
    fitted = ranked.model_copy(
        update={
            "entries": [
                entry.model_copy(
                    update={"bullets": [b for b in entry.bullets if b.fact_id not in dropped_facts]}
                )
                for entry in ranked.entries
                if entry.entry_id not in dropped_entries
            ]
        }
    )
    result = TailorResult(
        tailored=ranked,
        requirements=_REQUIREMENTS,
        rewritten=list(rewrites),
        reverted=[_REVERTED_FACT] if tailored else [],
        attempts=3 if tailored else 1,
        violations=[_REVERTED] if tailored else [],
    )
    tex = render(master, fitted, settings.resume_template)
    pdf_path, compiled = await _compile(tex, settings)
    fit = FitResult(
        tailored=fitted,
        tex=tex,
        pdf_path=pdf_path,
        pages=1,
        dropped_fact_ids=[*dropped_facts, *_facts_of(ranked, dropped_entries)],
        dropped_entry_ids=dropped_entries,
        dropped_sections=[],
    )
    # A placeholder PDF holds none of the bullets, so that resume can't count as verified.
    missing = (
        missing_bullets(await asyncio.to_thread(extract_text, pdf_path), fitted.bullets)
        if compiled
        else fitted.bullets
    )
    version = await store_resume(
        session, app, master=master, result=result, fit=fit, missing=missing
    )
    app.resume_version_id = version.id
    await transition_application(session, app, ApplicationStatus.TAILORED)


def _facts_of(resume: TailoredResume, entry_ids: list[str]) -> list[str]:
    return [b.fact_id for e in resume.entries if e.entry_id in entry_ids for b in e.bullets]


async def _compile(tex: str, settings: Settings) -> tuple[Path, bool]:
    if shutil.which(settings.tectonic_bin):
        try:
            return await Compiler.from_settings(settings)(tex), True
        except CompileError:
            pass
    placeholder = settings.artifacts_dir / "demo" / "placeholder.pdf"
    placeholder.parent.mkdir(parents=True, exist_ok=True)
    writer = PdfWriter()
    writer.add_blank_page(width=612, height=792)
    writer.write(placeholder)
    return placeholder, False


async def _seed_outreach(
    session: AsyncSession,
    halcyon: Job,
    in_review: Application,
    pinecrest: Job,
    submitted: Application,
) -> None:
    """People at two companies, with drafts at every step from review to a reply."""
    now = datetime.now(UTC)
    priya = await _contact(
        session,
        halcyon,
        "Priya Natarajan",
        "Technical Recruiter",
        kind=ContactKind.RECRUITER,
        email="priya@example.com",
        email_status=EmailStatus.LIKELY,
        email_confidence=0.8,
        source="team_page",
        source_url="https://halcyon.example/team",
    )
    lena = await _contact(
        session,
        halcyon,
        "Lena Park",
        "Software Engineer, Robotics Platform",
        kind=ContactKind.ALUMNI,
        team="Robotics Platform",
        email="lena.park@halcyon.example",
        email_status=EmailStatus.VERIFIED,
        email_confidence=0.97,
        linkedin_url="https://www.linkedin.com/in/lena-park-example",
        source="web_search",
        source_url="https://search.example/lena-park",
    )
    omar = await _contact(
        session,
        halcyon,
        "Omar Haddad",
        "Engineering Manager, Platform",
        kind=ContactKind.HIRING_MANAGER,
        team="Platform",
        email="ohaddad@halcyon.example",
        email_status=EmailStatus.UNVERIFIED,
        email_confidence=0.45,
        source="team_page",
        source_url="https://halcyon.example/about",
    )
    marcus = await _contact(
        session,
        pinecrest,
        "Marcus Bell",
        "Engineering Manager, Platform",
        kind=ContactKind.HIRING_MANAGER,
        team="Platform",
        linkedin_url="https://www.linkedin.com/in/marcus-bell-example",
        source="web_search",
    )
    dana = await _contact(
        session,
        pinecrest,
        "Dana Whitfield",
        "University Recruiter",
        kind=ContactKind.RECRUITER,
        email="dana.whitfield@pinecrest.example",
        email_status=EmailStatus.LIKELY,
        email_confidence=0.85,
        source="team_page",
        source_url="https://pinecrest.example/people",
    )
    sam = await _contact(
        session,
        pinecrest,
        "Sam Okafor",
        "Software Engineer, Platform",
        kind=ContactKind.ENGINEER,
        team="Platform",
        email="sam.okafor@pinecrest.example",
        email_status=EmailStatus.UNVERIFIED,
        email_confidence=0.5,
        github_login="sokafor-demo",
        source="github,team_page",
        source_url="https://github.com/sokafor-demo",
    )

    await _draft(
        session,
        priya,
        in_review,
        kind=OutreachKind.RECRUITER_EMAIL,
        subject="Backend Engineer, New Grad application",
        body="Hi Priya,\n\nI hope this finds you well. I just applied for the Backend Engineer, "
        "New Grad role. Last summer I built a Go rate limiter for 40+ internal APIs at Cobalt "
        "Labs, and Halcyon's platform work looks like a close match. Would you have 15 minutes "
        "to talk about the team?\n\nThanks,\nJordan",
        violations=["filler to cut: hope this finds you well"],
    )
    await _draft(
        session,
        marcus,
        submitted,
        kind=OutreachKind.LINKEDIN_CONNECTION_NOTE,
        subject=None,
        body="Hi Marcus, I applied to the Platform Engineer role on your team. I moved 12 services "
        "onto a shared Helm chart at Cobalt Labs and would love to hear how Pinecrest ships.",
    )

    scheduled = await _draft(
        session,
        dana,
        submitted,
        kind=OutreachKind.RECRUITER_EMAIL,
        subject="Platform Engineer (Entry Level) application",
        body="Hi Dana,\n\nI applied for the Platform Engineer (Entry Level) role last week. At "
        "Cobalt Labs I migrated 12 services from hand-written Kubernetes manifests to a shared "
        "Helm chart. Could you pass my application to the platform team?\n\nThanks,\nJordan",
    )
    await _approve(session, scheduled)
    scheduled.scheduled_for = (now + timedelta(days=1)).replace(minute=23, second=0, microsecond=0)
    await transition_outreach(session, scheduled, OutreachStatus.SCHEDULED)

    replied = await _draft(
        session,
        lena,
        in_review,
        kind=OutreachKind.ALUMNI_EMAIL,
        subject="Fellow Northfield State grad, Backend Engineer role",
        body="Hi Lena,\n\nI'm finishing my CS degree at Northfield State and applied for the "
        "Backend Engineer, New Grad role at Halcyon. I built a Go rate limiter that cut "
        "noisy-neighbor incidents by 70% at Cobalt Labs. Would you be up for a short chat about "
        "the team?\n\nThanks,\nJordan",
    )
    await _sent(session, replied, now - timedelta(days=4), "demo-thread-lena")
    replied.replied_at = lena.replied_at = now - timedelta(days=1)
    await transition_outreach(session, replied, OutreachStatus.REPLIED)

    bounced = await _draft(
        session,
        omar,
        in_review,
        kind=OutreachKind.HIRING_MANAGER_EMAIL,
        subject="Backend Engineer, New Grad on the Platform team",
        body="Hi Omar,\n\nI applied for the Backend Engineer, New Grad role. At Cobalt Labs I "
        "built a Go rate limiter across 40+ internal APIs. Would a short call about the "
        "Platform team work for you?\n\nThanks,\nJordan",
    )
    await _sent(session, bounced, now - timedelta(days=3), "demo-thread-omar")
    bounced.bounced_at = now - timedelta(days=3) + timedelta(minutes=2)
    omar.email_status = EmailStatus.INVALID
    await transition_outreach(session, bounced, OutreachStatus.BOUNCED, reason="it bounced")

    unanswered = await _draft(
        session,
        sam,
        submitted,
        kind=OutreachKind.HIRING_MANAGER_EMAIL,
        subject="Platform Engineer (Entry Level), Helm migration work",
        body="Hi Sam,\n\nI applied for the Platform Engineer (Entry Level) role on your team. "
        "At Cobalt Labs I moved 12 services onto a shared Helm chart. Would you be open to a "
        "short call about how the team works?\n\nThanks,\nJordan",
    )
    await _sent(session, unanswered, now - timedelta(days=8), "demo-thread-sam")
    await _draft(
        session,
        sam,
        submitted,
        kind=OutreachKind.FOLLOW_UP_EMAIL,
        subject="Re: Platform Engineer (Entry Level), Helm migration work",
        body="Hi Sam,\n\nFollowing up on my note from last week about the Platform Engineer "
        "role. Is a short call still possible?\n\nThanks,\nJordan",
        follow_up_of=unanswered,
    )


async def _contact(
    session: AsyncSession, job: Job, full_name: str, title: str, **fields: object
) -> Contact:
    fields.setdefault("alumni", fields.get("kind") is ContactKind.ALUMNI)
    contact = Contact(
        company_id=job.company_id, full_name=full_name, title=title, confidence=0.9, **fields
    )
    session.add(contact)
    await session.flush()
    return contact


async def _draft(
    session: AsyncSession,
    contact: Contact,
    app: Application,
    *,
    kind: OutreachKind,
    subject: str | None,
    body: str,
    violations: list[str] | None = None,
    follow_up_of: OutreachDraft | None = None,
) -> OutreachDraft:
    draft = OutreachDraft(
        contact_id=contact.id,
        application_id=app.id,
        channel=channel_for(kind),
        kind=kind,
        status=OutreachStatus.DRAFT,
        to_email=contact.email if channel_for(kind) is OutreachChannel.EMAIL else None,
        to_name=contact.full_name,
        subject=subject,
        body=body,
        fact_ids=["exp.cobalt.1"],
        violations=violations or [],
        follow_up_of_id=follow_up_of.id if follow_up_of else None,
        gmail_thread_id=follow_up_of.gmail_thread_id if follow_up_of else None,
    )
    session.add(draft)
    await session.flush()
    record_event(session, EntityType.OUTREACH, draft.id, "created", {"contact_id": str(contact.id)})
    reason = f"check before sending: {'; '.join(violations)}" if violations else None
    return await transition_outreach(session, draft, OutreachStatus.PENDING_REVIEW, reason=reason)


async def _approve(session: AsyncSession, draft: OutreachDraft) -> None:
    review = await session.scalar(
        select(ReviewItem).where(
            ReviewItem.subject_id == draft.id, ReviewItem.status == ReviewStatus.PENDING
        )
    )
    assert review is not None
    await resolve_review(session, review, ReviewStatus.APPROVED)


async def _sent(session: AsyncSession, draft: OutreachDraft, at: datetime, thread: str) -> None:
    await _approve(session, draft)
    draft.scheduled_for = draft.send_claimed_at = at
    await transition_outreach(session, draft, OutreachStatus.SCHEDULED)
    await transition_outreach(session, draft, OutreachStatus.SENDING)
    await transition_outreach(session, draft, OutreachStatus.SENT)
    draft.sent_at = at
    draft.gmail_thread_id = thread
    draft.gmail_message_id = f"{thread}-1"
    draft.rfc_message_id = f"<{thread}@mail.example>"
    draft.thread_checked_at = datetime.now(UTC) - timedelta(minutes=20)


def _field(key: str, label: str, kind: str, *, required: bool = True, **extra: object) -> FormField:
    return FormField.model_validate(
        {"key": key, "label": label, "kind": kind, "required": required, **extra}
    )


def _contact_fields(prefix: str) -> list[FormField]:
    return [
        _field(f"#{prefix}first_name", "First Name", "text"),
        _field(f"#{prefix}last_name", "Last Name", "text"),
        _field(f"#{prefix}email", "Email", "email"),
        _field(f"#{prefix}phone", "Phone", "tel"),
    ]


def _contact_answers(prefix: str) -> list[Answer]:
    values = ["Jordan", "Example", "jordan@example.com", "+1 412 555 0134"]
    keys = ["first_name", "last_name", "email", "phone"]
    return [
        Answer(field_key=f"#{prefix}{key}", value=value, source="profile", confidence=0.98)
        for key, value in zip(keys, values, strict=True)
    ]


async def _prepare_halcyon(session: AsyncSession, app: Application, settings: Settings) -> None:
    version = await session.get_one(ResumeVersion, app.resume_version_id)
    fields = [
        *_contact_fields(""),
        _field("#resume", "Resume/CV", "file"),
        _field(
            "#question_authorized",
            "Are you legally authorized to work in the United States?",
            "select",
            options=["Yes", "No"],
        ),
        _field(
            "#question_sponsorship",
            "Will you now or in the future require visa sponsorship?",
            "select",
            options=["Yes", "No"],
        ),
        _field(
            "#question_why",
            "Why do you want to work at Halcyon Robotics?",
            "textarea",
            required=False,
        ),
        _field(
            "#question_heard",
            "How did you hear about this job?",
            "combobox",
            required=False,
            options=["LinkedIn", "Company website", "Referral", "University career fair", "Other"],
        ),
    ]
    answers = [
        *_contact_answers(""),
        Answer(
            field_key="#resume",
            value=FileRef(kind="resume", path=Path(version.pdf_path or "resume.pdf")),
            source="resume",
            confidence=1.0,
            rationale="the resume tailored for this job",
        ),
        Answer(
            field_key="#question_authorized",
            value="Yes",
            source="profile",
            confidence=0.97,
            rationale="work_authorization.authorized_us in profile.yaml",
        ),
        Answer(
            field_key="#question_sponsorship",
            value="No",
            source="profile",
            confidence=0.95,
            rationale="work_authorization.needs_sponsorship_future in profile.yaml",
        ),
        Answer(
            field_key="#question_why",
            value="Halcyon's fleet software runs on the same Go and PostgreSQL stack I used for "
            "a rate limiter at Cobalt Labs, and I'd like to work on systems that move real robots.",
            source="llm",
            confidence=0.6,
            rationale="drafted from the job description and the Cobalt Labs experience; essays "
            "are capped at 60% so a person reads them",
        ),
    ]
    unanswered = [
        Unanswered(field_key="#question_heard", reason="no rule or saved answer fits"),
    ]
    fills = [
        FieldFill(
            field_key=a.field_key,
            label=next(f.label for f in fields if f.key == a.field_key),
            expected=a.value if not isinstance(a.value, FileRef) else a.value.path.name,
            actual=a.value if not isinstance(a.value, FileRef) else a.value.path.name,
            ok=True,
        )
        for a in answers
    ]
    _add_form(
        session,
        app,
        settings,
        adapter="greenhouse",
        fields=fields,
        answers=answers,
        unanswered=unanswered,
        blockers=[],
        fills=fills,
    )


async def _prepare_brightwater(session: AsyncSession, app: Application, settings: Settings) -> None:
    sponsorship = "#cards[sponsorship]"
    fields = [
        *_contact_fields("lever_"),
        _field("#lever_urls_linkedin", "LinkedIn URL", "url", required=False),
        _field(
            sponsorship,
            "Will you require visa sponsorship to work for Brightwater Analytics?",
            "radio",
            options=["Yes", "No"],
        ),
        _field(
            "#cards[start]",
            "When can you start?",
            "select",
            options=["Immediately", "Within a month", "Summer 2026", "Later"],
        ),
    ]
    answers = [
        *_contact_answers("lever_"),
        Answer(
            field_key="#lever_urls_linkedin",
            value="https://www.linkedin.com/in/jordan-example",
            source="profile",
            confidence=0.98,
        ),
        Answer(
            field_key="#cards[start]",
            value="Summer 2026",
            source="llm",
            confidence=0.55,
            rationale="earliest_start in profile.yaml is 2026-06-01; the closest option",
        ),
    ]
    unanswered = [
        Unanswered(field_key=sponsorship, reason="profile.yaml doesn't say"),
    ]
    blockers = [
        Blocker(
            reason=Reason.REQUIRED_UNANSWERED,
            detail="Will you require visa sponsorship?: profile.yaml doesn't say",
            field_key=sponsorship,
        ),
        Blocker(
            reason=Reason.LOW_CONFIDENCE,
            detail="When can you start?: 55% sure of 'Summer 2026'",
            field_key="#cards[start]",
        ),
    ]
    _add_form(
        session,
        app,
        settings,
        adapter="lever",
        fields=fields,
        answers=answers,
        unanswered=unanswered,
        blockers=blockers,
        fills=[],
    )


def _add_form(
    session: AsyncSession,
    app: Application,
    settings: Settings,
    *,
    adapter: str,
    fields: list[FormField],
    answers: list[Answer],
    unanswered: list[Unanswered],
    blockers: list[Blocker],
    fills: list[FieldFill],
) -> None:
    screenshot = settings.artifacts_dir / "demo" / f"{adapter}-prepared.png"
    screenshot.parent.mkdir(parents=True, exist_ok=True)
    screenshot.write_bytes(_placeholder_png(640, 860))
    session.add(
        PreparedForm(
            application_id=app.id,
            resume_version_id=app.resume_version_id,
            adapter=adapter,
            form_url=f"https://jobs.example.com/{adapter}/apply",
            fields=[f.model_dump(mode="json") for f in fields],
            answers=[a.model_dump(mode="json") for a in answers],
            unanswered=[u.model_dump(mode="json") for u in unanswered],
            blockers=[b.model_dump(mode="json") for b in blockers],
            fill_report=[f.model_dump(mode="json") for f in fills],
            screenshot_path=str(screenshot),
            prepared_at=datetime.now(UTC) - timedelta(minutes=20),
        )
    )


def _placeholder_png(width: int, height: int) -> bytes:
    """A grey page with a darker header band and form-ish rows, standing in for a screenshot."""
    page, margin = bytes([0xF6]), 40
    field_row = page * margin + bytes([0xDD]) * (width - 2 * margin) + page * margin
    rows = []
    for y in range(height):
        if y < 72:
            line = bytes([0x3A]) * width
        elif 30 <= y % 90 < 66 and 120 <= y < height - 60:
            line = field_row
        else:
            line = page * width
        rows.append(b"\x00" + line)

    def chunk(kind: bytes, data: bytes) -> bytes:
        body = kind + data
        return struct.pack(">I", len(data)) + body + struct.pack(">I", zlib.crc32(body))

    header = struct.pack(">IIBBBBB", width, height, 8, 0, 0, 0, 0)
    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", header)
        + chunk(b"IDAT", zlib.compress(b"".join(rows)))
        + chunk(b"IEND", b"")
    )


def _record_ingest_run(session: AsyncSession) -> None:
    started = datetime.now(UTC) - timedelta(minutes=30)
    report = IngestionReport(
        status=RunStatus.FINISHED,
        started_at=started,
        finished_at=started + timedelta(seconds=48),
        counts=IngestionCounts(
            emails_listed=6,
            postings=len(LISTINGS) + 2,
            jobs_considered=len(LISTINGS),
            ats_matched=3,
            duplicates_merged=2,
            platform_only=1,
            scored=len(LISTINGS),
            below_min=2,
            applied=3,
            tailor_enqueued=2,
        ),
    )
    record_event(session, EntityType.INGEST_RUN, report.run_id, "run", report.payload())
