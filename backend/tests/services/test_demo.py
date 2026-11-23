from datetime import UTC, datetime, timedelta
from pathlib import Path

import anyio
import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from teky.config import REPO_ROOT, Settings
from teky.db.base import Base
from teky.db.models import (
    Application,
    Company,
    Contact,
    Event,
    Job,
    JobRating,
    OAuthCredential,
    OutreachDraft,
    PreparedForm,
    ResumeVersion,
    ReviewItem,
)
from teky.domain.applications import ApplicationStatus
from teky.domain.enums import (
    ApplicationChannel,
    ContactKind,
    RatingSource,
    ReviewKind,
    ReviewStatus,
)
from teky.domain.outreach import OutreachKind, OutreachStatus
from teky.resume.models import TailoredSnapshot, load_master
from teky.resume.pdf import page_count
from teky.services import demo
from teky.services.analytics import build_analytics
from teky.services.demo import DemoRefused, seed_demo
from tests.resume.samples import blank_pdf, tectonic_copying

pytestmark = pytest.mark.db

EXAMPLE = REPO_ROOT / "resume/example.yaml"


@pytest.fixture
def demo_settings(settings: Settings, tmp_path: Path) -> Settings:
    tectonic = tectonic_copying(tmp_path, blank_pdf(tmp_path / "one.pdf", 1))
    return settings.model_copy(
        update={
            "artifacts_dir": tmp_path / "artifacts",
            "tectonic_bin": tectonic,
            "resume_path": EXAMPLE,
            "demo": True,
        }
    )


@pytest.fixture
def readable(monkeypatch: pytest.MonkeyPatch) -> None:
    # The fake tectonic makes a blank PDF; read it back as if every bullet were on it.
    facts = load_master(EXAMPLE).facts.values()
    text = "\n".join([*(fact.text for fact in facts), *demo._REWRITES.values()])
    monkeypatch.setattr(demo, "extract_text", lambda _: text)


async def _counts(db: AsyncSession) -> dict[str, int]:
    counts = {}
    for table in Base.metadata.sorted_tables:
        counts[table.name] = await db.scalar(select(func.count()).select_from(table)) or 0
    return counts


async def _by_status(db: AsyncSession) -> dict[ApplicationStatus, Application]:
    """The applications seeded for the queues, one per status; the history is left out."""
    history = {company for company, *_ in demo.HISTORY}
    apps = await db.scalars(
        select(Application).join(Job).join(Company).where(Company.name.not_in(history))
    )
    return {app.status: app for app in apps}


@pytest.mark.usefixtures("readable")
async def test_seeds_a_dashboards_worth_of_data(db: AsyncSession, demo_settings: Settings) -> None:
    assert await seed_demo(db, demo_settings)

    jobs = list(await db.scalars(select(Job)))
    assert len(jobs) == len(demo.LISTINGS) + len(demo.HISTORY)
    assert all(job.fit_score is not None for job in jobs)
    apps = await _by_status(db)
    assert set(apps) == {
        ApplicationStatus.PENDING_REVIEW,
        ApplicationStatus.NEEDS_HUMAN,
        ApplicationStatus.SUBMITTED,
        ApplicationStatus.APPROVED,
        ApplicationStatus.REJECTED,
    }
    copilot = apps[ApplicationStatus.APPROVED]
    assert copilot.channel is ApplicationChannel.COPILOT
    assert copilot.resume_version_id is not None
    assert apps[ApplicationStatus.NEEDS_HUMAN].failure_reason

    in_review = apps[ApplicationStatus.PENDING_REVIEW]
    version = await db.get_one(ResumeVersion, in_review.resume_version_id)
    assert version.verified
    assert version.pdf_path is not None
    assert page_count(Path(version.pdf_path)) == 1
    assert version.tailored is not None
    snapshot = TailoredSnapshot.model_validate(version.tailored)
    assert any(b.rewritten for b in snapshot.bullets)
    assert any(b.fallback_reason for b in snapshot.bullets)
    assert snapshot.dropped_fact_ids
    assert snapshot.dropped_entry_ids
    assert snapshot.resume.source_fact_ids == version.source_fact_ids

    pending = list(await db.scalars(select(ReviewItem).where(ReviewItem.status == "pending")))
    assert sorted(item.kind for item in pending) == sorted(
        [ReviewKind.APPLICATION, ReviewKind.NEEDS_HUMAN, *[ReviewKind.OUTREACH] * 3]
    )
    drafts = list(await db.scalars(select(OutreachDraft)))
    assert sorted(d.status for d in drafts) == sorted(
        [
            *[OutreachStatus.PENDING_REVIEW] * 3,
            OutreachStatus.SCHEDULED,
            *[OutreachStatus.SENT] * 3,
            *[OutreachStatus.REPLIED] * 4,
            OutreachStatus.BOUNCED,
        ]
    )
    [follow_up] = [d for d in drafts if d.follow_up_of_id is not None]
    assert follow_up.kind is OutreachKind.FOLLOW_UP_EMAIL
    assert any(d.violations for d in drafts)
    approved = await db.scalar(
        select(func.count()).where(ReviewItem.status == ReviewStatus.APPROVED)
    )
    # Two applications and four emails, then the history's applications and emails.
    assert approved == 6 + len(demo.HISTORY) + len(demo.HISTORY_OUTREACH)
    assert {c.kind for c in await db.scalars(select(Contact))} == set(ContactKind) - {
        ContactKind.OTHER
    }

    submitted = apps[ApplicationStatus.SUBMITTED]
    moves = [
        (e.payload["from"], e.payload["to"])
        for e in await db.scalars(
            select(Event)
            .where(Event.entity_id == submitted.id, Event.kind == "status_changed")
            .order_by(Event.id)
        )
    ]
    assert moves[-3:] == [
        ("pending_review", "approved"),
        ("approved", "submitting"),
        ("submitting", "submitted"),
    ]
    assert await db.scalar(select(func.count()).where(Event.entity_type == "ingest_run")) == 1

    forms = {f.application_id: f for f in await db.scalars(select(PreparedForm))}
    assert set(forms) == {in_review.id, apps[ApplicationStatus.NEEDS_HUMAN].id}
    assert not forms[in_review.id].blockers
    assert forms[apps[ApplicationStatus.NEEDS_HUMAN].id].blockers
    for form in forms.values():
        assert form.screenshot_path is not None
        assert (await anyio.Path(form.screenshot_path).read_bytes()).startswith(b"\x89PNG")


@pytest.mark.usefixtures("readable")
async def test_the_history_gives_analytics_something_to_show(
    db: AsyncSession, demo_settings: Settings
) -> None:
    assert await seed_demo(db, demo_settings)

    today = datetime.now(UTC).date()
    report = await build_analytics(db, today - timedelta(days=90), today)
    kpis = report.kpis
    assert kpis.submitted == len(demo.HISTORY) + 1
    assert (kpis.interviews, kpis.offers) == (3, 1)
    assert kpis.responses == 7
    assert kpis.outreach_replied == 4
    assert {row.key for row in report.by_platform} >= {"linkedin", "handshake", "indeed"}
    # The story the page tells: reworded resumes against ones that kept the master's wording.
    by_resume = {row.key: row for row in report.by_resume}
    tailored = sum(1 for *_, rewrote, _, _ in demo.HISTORY if rewrote)
    assert by_resume["tailored"].total == tailored
    assert by_resume["master"].total == kpis.submitted - tailored
    assert sum(week.submitted for week in report.weekly) == kpis.submitted
    assert report.time_to_response.application_median_days is not None
    # Every history job is closed, so the open job list stays the queue's seven.
    open_jobs = await db.scalar(select(func.count()).where(Job.closed_at.is_(None)))
    assert open_jobs == len(demo.LISTINGS) - 1


@pytest.mark.usefixtures("readable")
async def test_history_ratings_are_dated_when_the_application_was_sent(
    db: AsyncSession, demo_settings: Settings
) -> None:
    assert await seed_demo(db, demo_settings)

    rows = (
        await db.execute(
            select(JobRating, Application)
            .join(Application, Application.job_id == JobRating.job_id)
            .where(
                JobRating.source == RatingSource.APPLIED,
                Application.status == ApplicationStatus.SUBMITTED,
            )
            .execution_options(populate_existing=True)
        )
    ).all()
    assert len(rows) > len(demo.HISTORY)
    for rating, app in rows:
        assert rating.rated_at == app.submitted_at


async def test_seeding_twice_changes_nothing(db: AsyncSession, demo_settings: Settings) -> None:
    assert await seed_demo(db, demo_settings)
    before = await _counts(db)

    assert not await seed_demo(db, demo_settings)
    assert await _counts(db) == before


async def test_a_pdf_without_the_bullets_is_not_verified(
    db: AsyncSession, demo_settings: Settings
) -> None:
    assert await seed_demo(db, demo_settings)

    app = (await _by_status(db))[ApplicationStatus.PENDING_REVIEW]
    version = await db.get_one(ResumeVersion, app.resume_version_id)
    assert not version.verified


async def test_refuses_a_master_without_the_demo_facts(
    db: AsyncSession, demo_settings: Settings, tmp_path: Path
) -> None:
    other = tmp_path / "master.yaml"
    other.write_text(EXAMPLE.read_text().replace("cobalt", "zinc"))
    with pytest.raises(DemoRefused, match=r"example\.yaml"):
        await seed_demo(db, demo_settings.model_copy(update={"resume_path": other}))
    assert await db.scalar(select(func.count()).select_from(Job)) == 0


async def test_without_tectonic_the_resume_is_a_placeholder(
    db: AsyncSession, demo_settings: Settings, tmp_path: Path
) -> None:
    no_tex = demo_settings.model_copy(update={"tectonic_bin": str(tmp_path / "no-tectonic")})

    assert await seed_demo(db, no_tex)

    app = (await _by_status(db))[ApplicationStatus.PENDING_REVIEW]
    version = await db.get_one(ResumeVersion, app.resume_version_id)
    assert version.pdf_path is not None
    assert page_count(Path(version.pdf_path)) == 1
    assert not version.verified
    assert version.tailored is not None


async def test_refuses_to_seed_outside_demo_mode(db: AsyncSession, demo_settings: Settings) -> None:
    with pytest.raises(DemoRefused, match="TEKY_DEMO"):
        await seed_demo(db, demo_settings.model_copy(update={"demo": False}))
    assert await db.scalar(select(func.count()).select_from(Job)) == 0


async def test_refuses_to_seed_prod(db: AsyncSession, demo_settings: Settings) -> None:
    prod = demo_settings.model_copy(update={"env": "prod"})
    with pytest.raises(DemoRefused):
        await seed_demo(db, prod)
    assert await db.scalar(select(func.count()).select_from(Job)) == 0


async def test_refuses_a_database_with_a_mailbox_unless_it_is_a_scratch_one(
    db: AsyncSession, demo_settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The test database ends in _test; pretend it's the real one.
    monkeypatch.setattr(demo, "SCRATCH_SUFFIXES", ("_demo",))
    db.add(OAuthCredential(provider="gmail", encrypted_token=b"token"))
    await db.flush()

    with pytest.raises(DemoRefused, match="connected mailbox"):
        await seed_demo(db, demo_settings)
    assert await db.scalar(select(func.count()).select_from(Job)) == 0

    monkeypatch.setattr(demo, "SCRATCH_SUFFIXES", ("_demo", "_test"))
    assert await seed_demo(db, demo_settings)


async def test_seeds_a_database_that_holds_nothing_real(
    db: AsyncSession, demo_settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    # compose.demo.yaml seeds a fresh database called plain "teky".
    monkeypatch.setattr(demo, "SCRATCH_SUFFIXES", ("_demo",))
    assert await seed_demo(db, demo_settings)
