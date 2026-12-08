import uuid
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from teky.db.models import Application, Event, Job, JobSourceRecord
from teky.domain.applications import ApplicationStatus
from teky.domain.enums import AtsProvider, DescriptionSource, EntityType
from teky.services import practice
from teky.services.applying import due_for_prepare
from teky.services.practice import NotPractice
from tests.factories import DESCRIPTION, make_application, make_job

pytestmark = pytest.mark.db

S = ApplicationStatus
NOW = datetime.now(UTC)


async def job_at(
    db: AsyncSession,
    url: str,
    *,
    company: str,
    ats: AtsProvider | None = AtsProvider.GREENHOUSE,
    description: str | None = None,
) -> Job:
    job = await make_job(db, company=company, description=description)
    job.apply_url = url
    job.ats_provider = ats
    job.ats_job_id = str(uuid.uuid4()) if ats else None
    await db.flush()
    return job


async def practised(db: AsyncSession, job: Job, *, ago: timedelta) -> Application:
    app = await make_application(db, job, S.WITHDRAWN, practice=True)
    app.created_at = NOW - ago
    await db.flush()
    return app


async def test_pick_spreads_over_ats_and_host_groups_before_repeating(db: AsyncSession) -> None:
    for i in range(3):
        await job_at(db, f"https://boards.greenhouse.io/acme{i}/jobs/{i}", company=f"Green {i}")
    await job_at(db, "https://jobs.lever.co/beta/1", company="Beta", ats=AtsProvider.LEVER)
    await job_at(
        db,
        "https://cvs.wd1.myworkdayjobs.com/en-US/careers/job/1",
        company="Cvs",
        ats=AtsProvider.WORKDAY,
    )

    picked = await practice.pick(db, 3, now=NOW)

    assert sorted(p.ats for p in picked.picks) == ["greenhouse", "lever", "workday"]
    apps = list(await db.scalars(select(Application)))
    assert len(apps) == 3
    assert all(a.practice and a.status is S.MATCHED for a in apps)


async def test_pick_prefers_groups_never_practised_on(db: AsyncSession) -> None:
    old = await job_at(db, "https://jobs.lever.co/beta/1", company="Old", ats=AtsProvider.LEVER)
    await practised(db, old, ago=timedelta(days=3))
    await job_at(db, "https://jobs.lever.co/beta/2", company="Beta", ats=AtsProvider.LEVER)
    await job_at(db, "https://jobs.ashbyhq.com/gamma/1", company="Gamma", ats=AtsProvider.ASHBY)

    picked = await practice.pick(db, 1, now=NOW)

    assert [p.ats for p in picked.picks] == ["ashby"]


async def test_pick_tells_workday_tenants_on_a_shared_host_apart(db: AsyncSession) -> None:
    shared = "https://wd1.myworkdaysite.com/recruiting/{}/External/job/1"
    acme = await job_at(db, shared.format("acme"), company="Acme", ats=AtsProvider.WORKDAY)
    await practised(db, acme, ago=timedelta(days=2))
    lever = await job_at(db, "https://jobs.lever.co/zeta/1", company="Zeta", ats=AtsProvider.LEVER)
    await practised(db, lever, ago=timedelta(days=3))
    await job_at(db, shared.format("beta"), company="Beta", ats=AtsProvider.WORKDAY)
    await job_at(db, "https://jobs.lever.co/zeta/2", company="Zed", ats=AtsProvider.LEVER)

    picked = await practice.pick(db, 1, now=NOW)

    assert [p.company for p in picked.picks] == ["Beta"]


async def test_pick_never_takes_a_blocked_host(db: AsyncSession) -> None:
    await job_at(db, "https://www.linkedin.com/jobs/view/1", company="Linked")
    await job_at(db, "https://www.indeed.com/viewjob?jk=1", company="Indeed Co", ats=None)

    picked = await practice.pick(db, 5, now=NOW)

    assert picked.picks == []
    assert picked.link_misses == 2
    assert await db.scalar(select(Application.id)) is None


async def test_a_job_with_no_company_or_ats_link_is_a_link_miss(db: AsyncSession) -> None:
    await job_at(db, "https://www.linkedin.com/comm/jobs/view/9", company="Copilot", ats=None)
    await job_at(db, "https://careers.delta.example/jobs/1", company="Delta", ats=None)

    picked = await practice.pick(db, 5, now=NOW)

    assert [(p.company, p.ats, p.host) for p in picked.picks] == [
        ("Delta", "unknown", "careers.delta.example")
    ]
    assert picked.link_misses == 1


async def test_pick_skips_systems_teky_never_fills(db: AsyncSession) -> None:
    await job_at(
        db, "https://eeho.fa.us2.oraclecloud.com/job/1", company="O", ats=AtsProvider.ORACLE
    )
    await job_at(db, "https://t.taleo.net/careersection/2/1", company="T", ats=AtsProvider.TALEO)
    await job_at(db, "https://jobs.sf.example/job/1", company="S", ats=AtsProvider.SUCCESSFACTORS)
    await job_at(
        db, "https://jobs.smartrecruiters.com/x/1", company="R", ats=AtsProvider.SMARTRECRUITERS
    )
    await job_at(db, "https://jobs.smartrecruiters.com/y/1", company="Y", ats=None)
    await job_at(
        db, "https://careers-i.icims.com/jobs/1/swe/job", company="I", ats=AtsProvider.ICIMS
    )
    await job_at(db, "https://boards.greenhouse.io/g/jobs/1", company="G")
    await job_at(db, "https://careers.delta.example/jobs/1", company="Delta", ats=None)

    picked = await practice.pick(db, 8, now=NOW)

    assert sorted(p.company for p in picked.picks) == ["Delta", "G"]
    assert picked.unfillable == 6
    assert picked.link_misses == 0


async def test_pick_skips_jobs_with_an_application_on_its_way(db: AsyncSession) -> None:
    real = await job_at(db, "https://boards.greenhouse.io/a/jobs/1", company="Real")
    await make_application(db, real, S.PENDING_REVIEW)
    running = await job_at(db, "https://jobs.lever.co/b/1", company="Running", ats=None)
    await make_application(db, running, S.TAILORED, practice=True)

    picked = await practice.pick(db, 5, now=NOW)

    assert picked.picks == []


async def test_pick_takes_one_job_per_company_per_day(db: AsyncSession) -> None:
    done = await job_at(db, "https://boards.greenhouse.io/acme/jobs/1", company="Acme")
    await practised(db, done, ago=timedelta(hours=20))
    await job_at(db, "https://jobs.lever.co/acme/2", company="Acme", ats=AtsProvider.LEVER)
    await job_at(db, "https://jobs.lever.co/beta/1", company="Beta", ats=AtsProvider.LEVER)
    await job_at(db, "https://jobs.lever.co/beta/2", company="Beta", ats=AtsProvider.LEVER)

    picked = await practice.pick(db, 5, now=NOW)

    assert [p.company for p in picked.picks] == ["Beta"]


async def test_a_company_practised_on_yesterday_can_go_again(db: AsyncSession) -> None:
    done = await job_at(db, "https://boards.greenhouse.io/acme/jobs/1", company="Acme")
    await practised(db, done, ago=timedelta(hours=25))
    await job_at(db, "https://boards.greenhouse.io/acme/jobs/2", company="Acme")

    picked = await practice.pick(db, 5, now=NOW)

    assert [p.company for p in picked.picks] == ["Acme"]


async def test_pick_holds_an_ats_host_to_four_runs_an_hour(db: AsyncSession) -> None:
    for i in range(3):
        done = await job_at(db, f"https://jobs.lever.co/old{i}/1", company=f"Old {i}")
        await practised(db, done, ago=timedelta(minutes=30))
    gone = await job_at(db, "https://jobs.lever.co/older/1", company="Older")
    await practised(db, gone, ago=timedelta(minutes=90))
    for i in range(3):
        await job_at(db, f"https://jobs.lever.co/new{i}/1", company=f"New {i}")

    picked = await practice.pick(db, 5, now=NOW)

    assert len(picked.picks) == 1
    assert picked.picks[0].host == "jobs.lever.co"


async def test_pick_skips_closed_jobs(db: AsyncSession) -> None:
    job = await job_at(db, "https://jobs.lever.co/c/1", company="Closed")
    job.closed_at = NOW
    await db.flush()

    assert (await practice.pick(db, 5, now=NOW)).picks == []


@pytest.fixture
def sessions(db: AsyncSession) -> async_sessionmaker[AsyncSession]:
    return async_sessionmaker(
        bind=db.bind, expire_on_commit=False, join_transaction_mode="create_savepoint"
    )


class Steps:
    def __init__(self, sessions: async_sessionmaker[AsyncSession]) -> None:
        self.sessions = sessions
        self.calls: list[tuple[str, uuid.UUID]] = []

    async def _move(self, app_id: uuid.UUID, *to: ApplicationStatus) -> None:
        async with self.sessions() as session, session.begin():
            app = await session.get_one(Application, app_id)
            app.status = to[-1]
            if to[-1] is S.NEEDS_HUMAN:
                app.failure_reason = "a question nobody answered"

    async def tailor(self, app_id: uuid.UUID) -> None:
        self.calls.append(("tailor", app_id))
        await self._move(app_id, S.TAILORED)

    async def attach(self, app_id: uuid.UUID) -> None:
        self.calls.append(("attach", app_id))
        await self._move(app_id, S.TAILORED)

    async def prepare(self, app_id: uuid.UUID) -> None:
        self.calls.append(("prepare", app_id))
        await self._move(app_id, S.NEEDS_HUMAN)


async def test_run_tailors_then_prepares_each_application(
    db: AsyncSession, sessions: async_sessionmaker[AsyncSession]
) -> None:
    described = await job_at(db, "https://jobs.lever.co/a/1", company="A", description=DESCRIPTION)
    bare = await job_at(db, "https://jobs.lever.co/b/1", company="B")
    first = await make_application(db, described, S.MATCHED, practice=True)
    second = await make_application(db, bare, S.MATCHED, practice=True)
    steps = Steps(sessions)

    ran = await practice.run(
        sessions,
        [first.id, second.id],
        tailor=steps.tailor,
        attach=steps.attach,
        prepare=steps.prepare,
    )

    assert steps.calls == [
        ("tailor", first.id),
        ("prepare", first.id),
        ("attach", second.id),
        ("prepare", second.id),
    ]
    assert [(r.status, r.reason) for r in ran] == [
        (S.NEEDS_HUMAN, "a question nobody answered")
    ] * 2


async def test_run_skips_the_prepare_when_tailoring_gave_up(
    db: AsyncSession, sessions: async_sessionmaker[AsyncSession]
) -> None:
    job = await job_at(db, "https://jobs.lever.co/a/1", company="A", description=DESCRIPTION)
    app = await make_application(db, job, S.MATCHED, practice=True)
    steps = Steps(sessions)

    async def crash(app_id: uuid.UUID) -> None:
        raise RuntimeError("compile failed")

    ran = await practice.run(
        sessions, [app.id], tailor=crash, attach=steps.attach, prepare=steps.prepare
    )

    assert steps.calls == []
    assert ran[0].status is S.MATCHED


async def test_prepare_again_refuses_a_real_application(
    db: AsyncSession, sessions: async_sessionmaker[AsyncSession]
) -> None:
    real = await make_application(db, status=S.NEEDS_HUMAN)
    trial = await make_application(db, status=S.NEEDS_HUMAN, practice=True)
    steps = Steps(sessions)

    with pytest.raises(NotPractice, match=str(real.id)):
        await practice.prepare_again(sessions, [trial.id, real.id], prepare=steps.prepare, now=NOW)
    assert steps.calls == []

    ran, over = await practice.prepare_again(sessions, [trial.id], prepare=steps.prepare, now=NOW)
    assert over == []
    assert steps.calls == [("prepare", trial.id)]
    assert ran[0].status is S.NEEDS_HUMAN


async def filled(
    db: AsyncSession, app: Application, *, ago: timedelta, kind: str = "form_prepared"
) -> None:
    db.add(
        Event(
            entity_type=EntityType.APPLICATION,
            entity_id=app.id,
            kind=kind,
            payload={},
            created_at=NOW - ago,
        )
    )
    await db.flush()


async def test_the_worker_never_prepares_a_practice_run_by_itself(db: AsyncSession) -> None:
    real = await make_application(db, status=S.TAILORED)
    trial = await make_application(db, status=S.TAILORED, practice=True)
    for app in (real, trial):
        app.updated_at = NOW - timedelta(hours=1)
    await db.flush()

    due = await due_for_prepare(db)

    assert real.id in due
    assert trial.id not in due


async def test_a_fill_today_holds_the_company_back_however_old_the_pick(db: AsyncSession) -> None:
    old = await job_at(db, "https://boards.greenhouse.io/acme/jobs/1", company="Acme")
    app = await practised(db, old, ago=timedelta(days=5))
    await filled(db, app, ago=timedelta(hours=2), kind="prepare_failed")
    await job_at(db, "https://jobs.lever.co/acme/2", company="Acme", ats=AtsProvider.LEVER)

    assert (await practice.pick(db, 5, now=NOW)).picks == []


async def test_every_fill_this_hour_counts_against_the_host(db: AsyncSession) -> None:
    for i in range(2):
        done = await job_at(db, f"https://jobs.lever.co/old{i}/1", company=f"Old {i}")
        app = await practised(db, done, ago=timedelta(days=3))
        await filled(db, app, ago=timedelta(minutes=50))
        await filled(db, app, ago=timedelta(minutes=10))
    await job_at(db, "https://jobs.lever.co/new/1", company="New")

    assert (await practice.pick(db, 5, now=NOW)).picks == []


async def test_resuming_takes_practice_runs_left_waiting_first(db: AsyncSession) -> None:
    waiting = await job_at(db, "https://jobs.lever.co/a/1", company="A", ats=AtsProvider.LEVER)
    left = await make_application(db, waiting, S.TAILORED, practice=True)
    left.created_at = NOW - timedelta(hours=3)
    await job_at(db, "https://jobs.ashbyhq.com/b/1", company="B", ats=AtsProvider.ASHBY)
    await db.flush()

    first = await practice.pick(db, 1, now=NOW, resume=True)

    assert [(p.application_id, p.resumed) for p in first.picks] == [(left.id, True)]
    assert len(list(await db.scalars(select(Application)))) == 1


async def test_resuming_leaves_a_waiting_run_that_would_break_a_limit(db: AsyncSession) -> None:
    done = await job_at(db, "https://jobs.lever.co/a/1", company="A", ats=AtsProvider.LEVER)
    app = await practised(db, done, ago=timedelta(days=2))
    await filled(db, app, ago=timedelta(hours=1))
    other = await job_at(db, "https://jobs.lever.co/a/2", company="A", ats=AtsProvider.LEVER)
    left = await make_application(db, other, S.MATCHED, practice=True)
    await job_at(db, "https://jobs.ashbyhq.com/b/1", company="B", ats=AtsProvider.ASHBY)

    picked = await practice.pick(db, 5, now=NOW, resume=True)

    assert [(p.company, p.resumed) for p in picked.picks] == [("B", False)]
    assert left.id not in [p.application_id for p in picked.picks]


async def test_pick_leaves_out_undescribed_jobs_when_no_resume_pdf_was_uploaded(
    db: AsyncSession,
) -> None:
    await job_at(db, "https://jobs.lever.co/a/1", company="A", ats=AtsProvider.LEVER)
    await job_at(
        db,
        "https://jobs.ashbyhq.com/b/1",
        company="B",
        ats=AtsProvider.ASHBY,
        description=DESCRIPTION,
    )

    picked = await practice.pick(db, 8, now=NOW, uploaded_pdf=False)

    assert [p.company for p in picked.picks] == ["B"]
    assert picked.undescribed == 1


async def test_resuming_leaves_an_undescribed_run_when_no_resume_pdf_was_uploaded(
    db: AsyncSession,
) -> None:
    bare = await job_at(db, "https://jobs.lever.co/a/1", company="A", ats=AtsProvider.LEVER)
    left = await make_application(db, bare, S.MATCHED, practice=True)
    await job_at(
        db,
        "https://jobs.ashbyhq.com/b/1",
        company="B",
        ats=AtsProvider.ASHBY,
        description=DESCRIPTION,
    )

    picked = await practice.pick(db, 1, now=NOW, resume=True, uploaded_pdf=False)

    assert [(p.company, p.resumed) for p in picked.picks] == [("B", False)]
    assert left.id not in [p.application_id for p in picked.picks]


async def test_resuming_leaves_a_snippet_run_when_no_resume_pdf_was_uploaded(
    db: AsyncSession,
) -> None:
    teaser = "A neutral teaser sentence about the role. " * 12 + "…"
    cut = await job_at(
        db, "https://jobs.lever.co/a/1", company="A", ats=AtsProvider.LEVER, description=teaser
    )
    cut.description_source = DescriptionSource.SNIPPET
    await db.flush()
    left = await make_application(db, cut, S.MATCHED, practice=True)
    await job_at(
        db,
        "https://jobs.ashbyhq.com/b/1",
        company="B",
        ats=AtsProvider.ASHBY,
        description=DESCRIPTION,
    )

    picked = await practice.pick(db, 1, now=NOW, resume=True, uploaded_pdf=False)

    assert [(p.company, p.resumed) for p in picked.picks] == [("B", False)]
    assert left.id not in [p.application_id for p in picked.picks]


async def test_prepare_again_allows_two_rechecks_a_day_and_refuses_a_third(
    db: AsyncSession, sessions: async_sessionmaker[AsyncSession]
) -> None:
    once = await make_application(
        db,
        await job_at(db, "https://jobs.lever.co/a/1", company="A"),
        S.NEEDS_HUMAN,
        practice=True,
    )
    await filled(db, once, ago=timedelta(hours=3))
    twice = await make_application(
        db,
        await job_at(db, "https://jobs.ashbyhq.com/b/1", company="B"),
        S.NEEDS_HUMAN,
        practice=True,
    )
    await filled(db, twice, ago=timedelta(hours=5))
    await filled(db, twice, ago=timedelta(hours=2))
    thrice = await make_application(
        db,
        await job_at(db, "https://boards.greenhouse.io/c/jobs/1", company="C"),
        S.NEEDS_HUMAN,
        practice=True,
    )
    await filled(db, thrice, ago=timedelta(hours=6))
    await filled(db, thrice, ago=timedelta(hours=4))
    await filled(db, thrice, ago=timedelta(hours=2))
    steps = Steps(sessions)

    ran, over = await practice.prepare_again(
        sessions, [once.id, twice.id, thrice.id], prepare=steps.prepare, now=NOW
    )

    assert over == [thrice.id]
    assert steps.calls == [("prepare", once.id), ("prepare", twice.id)]
    assert [r.application_id for r in ran] == [once.id, twice.id]


async def test_prepare_again_is_held_back_by_another_fill_at_the_company(
    db: AsyncSession, sessions: async_sessionmaker[AsyncSession]
) -> None:
    other = await make_application(
        db,
        await job_at(db, "https://jobs.lever.co/a/1", company="A"),
        S.NEEDS_HUMAN,
        practice=True,
    )
    await filled(db, other, ago=timedelta(hours=3))
    mine = await make_application(
        db,
        await job_at(db, "https://jobs.lever.co/a/2", company="A"),
        S.NEEDS_HUMAN,
        practice=True,
    )
    fresh = await make_application(
        db,
        await job_at(db, "https://jobs.ashbyhq.com/b/1", company="B"),
        S.NEEDS_HUMAN,
        practice=True,
    )
    steps = Steps(sessions)

    ran, over = await practice.prepare_again(
        sessions, [mine.id, fresh.id], prepare=steps.prepare, now=NOW
    )

    assert over == [mine.id]
    assert steps.calls == [("prepare", fresh.id)]
    assert [r.application_id for r in ran] == [fresh.id]


async def test_an_after_fix_recheck_goes_past_the_day_limits_once_per_commit(
    db: AsyncSession, sessions: async_sessionmaker[AsyncSession]
) -> None:
    other = await make_application(
        db,
        await job_at(db, "https://jobs.lever.co/a/1", company="A"),
        S.NEEDS_HUMAN,
        practice=True,
    )
    await filled(db, other, ago=timedelta(hours=5))
    fixed = await make_application(
        db,
        await job_at(db, "https://jobs.ashbyhq.com/a/2", company="A"),
        S.NEEDS_HUMAN,
        practice=True,
    )
    for hours in (6, 4, 2):
        await filled(db, fixed, ago=timedelta(hours=hours))
    steps = Steps(sessions)

    ran, over = await practice.prepare_again(
        sessions, [fixed.id], prepare=steps.prepare, now=NOW, after_fix="abc123"
    )

    assert over == []
    assert steps.calls == [("prepare", fixed.id)]
    assert [r.application_id for r in ran] == [fixed.id]
    marks = (
        await db.scalars(
            select(Event).where(Event.entity_id == fixed.id, Event.kind == "practice_after_fix")
        )
    ).all()
    assert [m.payload for m in marks] == [{"sha": "abc123"}]

    ran, over = await practice.prepare_again(
        sessions, [fixed.id], prepare=steps.prepare, now=NOW, after_fix="abc123"
    )
    assert over == [fixed.id]
    assert ran == []

    ran, over = await practice.prepare_again(
        sessions, [fixed.id], prepare=steps.prepare, now=NOW, after_fix="def456"
    )
    assert over == []
    assert steps.calls == [("prepare", fixed.id)] * 2


async def test_an_after_fix_recheck_still_keeps_to_four_an_hour_on_a_host(
    db: AsyncSession, sessions: async_sessionmaker[AsyncSession]
) -> None:
    for i in range(3):
        done = await make_application(
            db,
            await job_at(db, f"https://jobs.lever.co/old{i}/1", company=f"Old {i}"),
            S.NEEDS_HUMAN,
            practice=True,
        )
        await filled(db, done, ago=timedelta(minutes=30))
    first, second = [
        await practised(
            db,
            await job_at(db, f"https://jobs.lever.co/new{i}/1", company=f"New {i}"),
            ago=timedelta(days=2),
        )
        for i in range(2)
    ]
    steps = Steps(sessions)

    ran, over = await practice.prepare_again(
        sessions, [first.id, second.id], prepare=steps.prepare, now=NOW, after_fix="abc123"
    )

    assert over == [second.id]
    assert steps.calls == [("prepare", first.id)]
    assert [r.application_id for r in ran] == [first.id]
    after_fix = await db.scalars(select(Event.entity_id).where(Event.kind == "practice_after_fix"))
    assert after_fix.all() == [first.id]


async def quinn_type(db: AsyncSession, job: Job) -> Job:
    await db.execute(
        update(JobSourceRecord)
        .where(JobSourceRecord.job_id == job.id)
        .values(raw={"practice_pool": practice.QUINN_POOL})
    )
    return job


async def pools_of(db: AsyncSession, maddox: int, quinn: int) -> None:
    for i in range(maddox):
        await job_at(db, f"https://careers.dev{i}.com/jobs/1", company=f"Dev {i}")
    for i in range(quinn):
        job = await job_at(db, f"https://careers.ba{i}.com/jobs/1", company=f"Ba {i}")
        await quinn_type(db, job)


async def test_about_three_in_ten_picks_are_quinn_type(db: AsyncSession) -> None:
    await pools_of(db, maddox=10, quinn=10)

    picked = await practice.pick(db, 10, now=NOW)

    assert sorted(p.pool for p in picked.picks).count(practice.QUINN_POOL) == 3
    assert all(
        p.host.startswith("careers.ba") for p in picked.picks if p.pool == practice.QUINN_POOL
    )


async def test_picks_one_at_a_time_still_reach_the_quinn_type_share(db: AsyncSession) -> None:
    await pools_of(db, maddox=10, quinn=10)

    pools = [(await practice.pick(db, 1, now=NOW)).picks[0].pool for _ in range(10)]

    assert pools.count(practice.QUINN_POOL) == 3
    assert pools[0] == "maddox"


async def test_either_pool_fills_in_when_the_other_has_no_job_left(db: AsyncSession) -> None:
    await pools_of(db, maddox=0, quinn=3)

    picked = await practice.pick(db, 3, now=NOW)

    assert [p.pool for p in picked.picks] == [practice.QUINN_POOL] * 3


async def test_a_pick_keeps_its_pool_when_the_jobs_tag_changes_later(db: AsyncSession) -> None:
    await pools_of(db, maddox=10, quinn=10)
    first = [(await practice.pick(db, 1, now=NOW)).picks[0] for _ in range(2)]
    assert [p.pool for p in first] == ["maddox", practice.QUINN_POOL]
    # Maddox's own query saw the Quinn-type job again and its tag went.
    await db.execute(update(JobSourceRecord).values(raw={}))
    await pools_of(db, maddox=0, quinn=10)

    # Still one Quinn-type pick of two, so the next three are Maddox-type, then one Quinn-type.
    pools = [(await practice.pick(db, 1, now=NOW)).picks[0].pool for _ in range(3)]

    assert pools == ["maddox", "maddox", practice.QUINN_POOL]


async def test_one_company_is_picked_once_a_day_across_both_pools(db: AsyncSession) -> None:
    await job_at(db, "https://careers.acme.com/jobs/1", company="Acme")
    await quinn_type(db, await job_at(db, "https://acme.wd1.myworkdayjobs.com/x/1", company="Acme"))

    picked = await practice.pick(db, 2, now=NOW)

    assert len(picked.picks) == 1


async def test_pick_takes_at_most_two_workday_jobs_a_run(db: AsyncSession) -> None:
    for i in range(4):
        await job_at(
            db,
            f"https://wd{i}co.wd1.myworkdayjobs.com/x/job/1",
            company=f"Wd {i}",
            ats=AtsProvider.WORKDAY,
        )
    for i in range(3):
        await job_at(db, f"https://boards.greenhouse.io/gh{i}/jobs/1", company=f"Green {i}")

    picked = await practice.pick(db, 7, now=NOW)

    assert len(picked.picks) == 5
    assert [p.ats for p in picked.picks].count("workday") == 2


async def test_pick_takes_one_job_per_workday_tenant_a_run(db: AsyncSession) -> None:
    for i, company in enumerate(("Acme", "Acme Labs"), start=1):
        await job_at(
            db,
            f"https://acme.wd1.myworkdayjobs.com/x/job/{i}",
            company=company,
            ats=AtsProvider.WORKDAY,
        )
    await job_at(db, "https://jobs.lever.co/beta/1", company="Beta", ats=AtsProvider.LEVER)

    picked = await practice.pick(db, 3, now=NOW)

    assert len(picked.picks) == 2
    assert [p.ats for p in picked.picks].count("workday") == 1


async def test_resumed_workday_runs_count_toward_the_workday_cap(db: AsyncSession) -> None:
    lefts = []
    for i in range(3):
        job = await job_at(
            db,
            f"https://wd{i}co.wd1.myworkdayjobs.com/x/job/1",
            company=f"Wd {i}",
            ats=AtsProvider.WORKDAY,
        )
        left = await make_application(db, job, S.MATCHED, practice=True)
        left.created_at = NOW - timedelta(hours=3) + timedelta(minutes=i)
        lefts.append(left)
    await job_at(
        db, "https://wd9co.wd1.myworkdayjobs.com/x/job/1", company="Wd 9", ats=AtsProvider.WORKDAY
    )
    await job_at(db, "https://jobs.lever.co/beta/1", company="Beta", ats=AtsProvider.LEVER)
    await db.flush()

    picked = await practice.pick(db, 5, now=NOW, resume=True)

    assert [(p.ats, p.resumed) for p in picked.picks] == [
        ("workday", True),
        ("workday", True),
        ("lever", False),
    ]
    assert lefts[2].id not in [p.application_id for p in picked.picks]


async def test_picks_one_at_a_time_still_reach_the_workday_cap(db: AsyncSession) -> None:
    for i in range(4):
        for j, company in enumerate((f"Wd {i}", f"Wd {i} Labs"), start=1):
            await job_at(
                db,
                f"https://wd{i}co.wd1.myworkdayjobs.com/x/job/{j}",
                company=company,
                ats=AtsProvider.WORKDAY,
            )

    picks = [p for _ in range(5) for p in (await practice.pick(db, 1, now=NOW)).picks]

    assert len(picks) == 2
    assert len({p.host for p in picks}) == 2


async def test_workday_cap_counts_workday_links_with_no_ats_linked(db: AsyncSession) -> None:
    for i in range(3):
        await job_at(
            db, f"https://wd{i}co.wd1.myworkdayjobs.com/x/job/1", company=f"Wd {i}", ats=None
        )
    for i in range(2):
        await job_at(
            db,
            f"https://wd{i}co.wd1.myworkdayjobs.com/x/job/2",
            company=f"Wd {i} Labs",
            ats=AtsProvider.WORKDAY,
        )

    picked = await practice.pick(db, 5, now=NOW)

    assert len(picked.picks) == 2
    assert len({p.host for p in picked.picks}) == 2


async def test_workday_cap_frees_up_an_hour_later(db: AsyncSession) -> None:
    for i in range(3):
        job = await job_at(
            db,
            f"https://wd{i}co.wd1.myworkdayjobs.com/x/job/1",
            company=f"Wd {i}",
            ats=AtsProvider.WORKDAY,
        )
        if i < 2:
            await practised(db, job, ago=timedelta(minutes=50 + 20 * i))
    await job_at(
        db, "https://wd9co.wd1.myworkdayjobs.com/x/job/1", company="Wd 9", ats=AtsProvider.WORKDAY
    )

    picked = await practice.pick(db, 3, now=NOW)

    assert len(picked.picks) == 1


def seed_entry(url: str, company: str = "Seedco", **extra: object) -> practice.SeedEntry:
    return practice.SeedEntry.model_validate(
        {"apply_url": url, "company": company, "title": "Business Analyst", **extra}
    )


async def test_seed_writes_fillable_jobs_and_skips_closed_ones(db: AsyncSession) -> None:
    hosted = uuid.uuid4()
    entries = [
        seed_entry("https://boards.greenhouse.io/seedco/jobs/123", hosted_app_id=str(hosted)),
        seed_entry("https://careers.example.com/apply/9", company="Example Corp"),
        seed_entry("https://jobs.lever.co/gone/1", company="Gone Inc", closed=True),
    ]

    got = await practice.seed(db, entries)

    assert (got.seeded, got.existing, got.merged, got.closed, got.unfillable) == (2, 0, 0, 1, [])
    jobs = {j.apply_url: j for j in await db.scalars(select(Job))}
    assert set(jobs) == {
        "https://boards.greenhouse.io/seedco/jobs/123",
        "https://careers.example.com/apply/9",
    }
    assert jobs["https://boards.greenhouse.io/seedco/jobs/123"].ats_provider is (
        AtsProvider.GREENHOUSE
    )
    assert jobs["https://careers.example.com/apply/9"].ats_provider is None
    raws = [r.raw for r in await db.scalars(select(JobSourceRecord))]
    assert {"hosted_app_id": str(hosted), "via": "practice_seed"} in raws


@pytest.mark.parametrize(
    "url",
    [
        "https://www.linkedin.com/jobs/view/1",
        "https://ca.indeed.com/viewjob?jk=abc",
        "HTTP://WWW.LINKEDIN.COM/jobs/view/1",
        "https://lnkd.in/abc123",
        "https://app.joinhandshake.com/jobs/1",
        "https://hiring.cafe/viewjob/abc",
        "https://mail.google.com/mail/u/0/#inbox/abc",
        "mailto:jobs@example.com",
        "https://www.adzuna.com/land/ad/123",
        "https://linkedin.com\\@careers.example.com/",
        "https://www.linked%69n.com/jobs/view/1",
        "https://user@careers.example.com/apply/1",
        "https://www.linkedín.com/jobs/view/1",
    ],
)
async def test_seed_never_writes_a_link_teky_must_not_open(db: AsyncSession, url: str) -> None:
    got = await practice.seed(db, [seed_entry(url)])

    assert (got.seeded, len(got.unfillable)) == (0, 1)
    assert await db.scalar(select(func.count()).select_from(Job)) == 0


async def test_seed_keeps_same_titled_jobs_in_different_places_apart(db: AsyncSession) -> None:
    got = await practice.seed(
        db,
        [
            seed_entry("https://careers.example.com/job/R1", location="Austin, TX"),
            seed_entry("https://careers.example.com/job/R2", location="Denver, CO"),
        ],
    )

    assert got.seeded == 2
    assert await db.scalar(select(func.count()).select_from(Job)) == 2


async def test_seed_reports_a_link_merged_into_another_job(db: AsyncSession) -> None:
    got = await practice.seed(
        db,
        [
            seed_entry("https://careers.example.com/job/R1", location="Austin, TX"),
            seed_entry("https://careers.example.com/job/R2", location="Austin, TX"),
        ],
    )

    assert (got.seeded, got.existing, got.merged) == (1, 0, 1)


async def test_seed_puts_quinns_jobs_in_the_quinn_pool(db: AsyncSession) -> None:
    await practice.seed(db, [seed_entry("https://jobs.lever.co/seedco/1")], persona="quinn")
    await practice.seed(db, [seed_entry("https://jobs.lever.co/seedco/2")], persona="sam")

    pools = {r.url: r.raw.get("practice_pool") for r in await db.scalars(select(JobSourceRecord))}
    assert pools == {
        "https://jobs.lever.co/seedco/1": "quinn",
        "https://jobs.lever.co/seedco/2": None,
    }


async def test_seed_twice_creates_no_duplicate_jobs(db: AsyncSession) -> None:
    entries = [
        seed_entry("https://boards.greenhouse.io/seedco/jobs/123"),
        seed_entry("https://careers.example.com/apply/9", company="Example Corp"),
    ]
    await practice.seed(db, entries)

    again = await practice.seed(db, entries)

    assert (again.seeded, again.existing) == (0, 2)
    assert await db.scalar(select(func.count()).select_from(Job)) == 2
    assert await db.scalar(select(func.count()).select_from(JobSourceRecord)) == 2


async def test_seeded_job_is_picked_on_an_empty_database(db: AsyncSession) -> None:
    await practice.seed(db, [seed_entry("https://jobs.ashbyhq.com/seedco/abc-123")])

    picked = await practice.pick(db, 1, now=NOW, uploaded_pdf=True)

    assert [(p.company, p.host) for p in picked.picks] == [("Seedco", "jobs.ashbyhq.com")]
