from datetime import UTC, datetime

import pytest
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from teky.db.models import Application, Company, Event, Job, JobSourceRecord, holds_job
from teky.domain.applications import ApplicationStatus
from teky.domain.enums import AtsProvider, DescriptionSource, JobSource
from teky.domain.jobs import JobPosting
from teky.services.descriptions import described
from teky.services.jobs import _insert_job, find_job, upsert_company, upsert_job_from_source
from tests.factories import DESCRIPTION, events_for, make_application, posting

pytestmark = pytest.mark.db

LONG_AGO = datetime(2000, 1, 1, tzinfo=UTC)


async def count(db: AsyncSession, model: type[Company | Job | JobSourceRecord | Event]) -> int:
    return await db.scalar(select(func.count()).select_from(model)) or 0


async def sources_of(db: AsyncSession, job: Job) -> dict[JobSource, str]:
    rows = await db.execute(
        select(JobSourceRecord.source, JobSourceRecord.external_id).where(
            JobSourceRecord.job_id == job.id
        )
    )
    return dict(rows.all())


async def test_upsert_company_matches_on_normalized_name(db: AsyncSession) -> None:
    first = await upsert_company(db, "Acme, Inc.")
    assert (await upsert_company(db, "ACME corp")).id == first.id
    assert (await upsert_company(db, "Acme Robotics")).id != first.id
    assert first.name == "Acme, Inc."


async def test_non_latin_company_names_stay_apart(db: AsyncSession) -> None:
    names = ["株式会社メルカリ", "Яндекс", "Озон", "!!!", "???"]
    companies = [await upsert_company(db, name) for name in names]
    assert len({c.id for c in companies}) == len(names)


async def test_filling_a_gap_bumps_updated_at(db: AsyncSession) -> None:
    company = await upsert_company(db, "Acme")
    await db.execute(update(Company).values(updated_at=LONG_AGO))
    await db.refresh(company)

    assert (await upsert_company(db, "Acme")).updated_at == LONG_AGO
    assert (await upsert_company(db, "Acme", domain="acme.example")).updated_at > LONG_AGO


async def test_upsert_company_fills_gaps_without_overwriting(db: AsyncSession) -> None:
    await upsert_company(db, "Acme", domain="acme.example")
    company = await upsert_company(
        db, "Acme", domain="evil.example", ats_provider=AtsProvider.LEVER, ats_slug="acme"
    )
    assert (company.domain, company.ats_provider, company.ats_slug) == (
        "acme.example",
        AtsProvider.LEVER,
        "acme",
    )


async def test_ingesting_the_same_posting_twice_is_a_no_op(db: AsyncSession) -> None:
    job = await upsert_job_from_source(db, posting())
    again = await upsert_job_from_source(db, posting())

    assert again.id == job.id
    assert await count(db, Job) == 1
    assert await count(db, Company) == 1
    assert await count(db, JobSourceRecord) == 1
    assert [e.kind for e in await events_for(db, job.id)] == ["discovered"]


async def test_one_role_seen_on_many_platforms_is_one_job(db: AsyncSession) -> None:
    greenhouse = posting(ats_provider=AtsProvider.GREENHOUSE, ats_job_id="gh-1")
    sightings = [
        greenhouse,
        posting(
            company_name="ACME",
            title="backend engineer",
            location="remote",
            source=JobSource.LINKEDIN,
            external_id="li-9",
        ),
        posting(
            company_name="Acme Inc",
            title="Backend  Engineer!",
            source=JobSource.INDEED,
            external_id="in-4",
        ),
        posting(source=JobSource.HANDSHAKE, external_id="hs-2"),
    ]
    jobs = [await upsert_job_from_source(db, p) for p in sightings]
    for p in sightings:
        await upsert_job_from_source(db, p)

    assert {j.id for j in jobs} == {jobs[0].id}
    assert await count(db, Job) == 1
    assert await sources_of(db, jobs[0]) == {
        JobSource.GREENHOUSE: "1",
        JobSource.LINKEDIN: "li-9",
        JobSource.INDEED: "in-4",
        JobSource.HANDSHAKE: "hs-2",
    }
    discovered = await db.scalar(select(func.count()).where(Event.kind == "discovered"))
    assert discovered == 1
    [event] = await events_for(db, jobs[0].id)
    assert event.payload == {"source": "greenhouse"}


async def test_ats_id_wins_over_a_changed_title(db: AsyncSession) -> None:
    job = await upsert_job_from_source(
        db, posting(ats_provider=AtsProvider.GREENHOUSE, ats_job_id="gh-1")
    )
    retitled = posting(
        title="Senior Backend Engineer", ats_provider=AtsProvider.GREENHOUSE, ats_job_id="gh-1"
    )
    assert (await upsert_job_from_source(db, retitled)).id == job.id
    assert await count(db, Job) == 1


async def test_ats_ids_are_learned_from_a_later_sighting(db: AsyncSession) -> None:
    job = await upsert_job_from_source(db, posting(source=JobSource.LINKEDIN, external_id="li"))
    await upsert_job_from_source(
        db, posting(ats_provider=AtsProvider.GREENHOUSE, ats_job_id="gh-1")
    )
    assert (job.ats_provider, job.ats_job_id) == (AtsProvider.GREENHOUSE, "gh-1")

    retitled = posting(
        title="Staff Backend Engineer", ats_provider=AtsProvider.GREENHOUSE, ats_job_id="gh-1"
    )
    assert (await upsert_job_from_source(db, retitled)).id == job.id


async def test_an_ats_sighting_replaces_an_aggregators_apply_link(db: AsyncSession) -> None:
    redirect = "https://www.adzuna.com/land/ad/4851235501?se=abc&v=1"
    job = await upsert_job_from_source(
        db, posting(source=JobSource.ADZUNA, external_id="az", apply_url=redirect, url=redirect)
    )
    await upsert_job_from_source(
        db, posting(ats_provider=AtsProvider.GREENHOUSE, ats_job_id="gh-1")
    )
    assert job.ats_job_id == "gh-1"
    assert job.apply_url == "https://boards.greenhouse.io/acme/jobs/1"


async def test_an_ats_sighting_replaces_an_emails_apply_link(db: AsyncSession) -> None:
    mail = "https://mail.google.com/mail/u/0/#all/a1"
    job = await upsert_job_from_source(
        db, posting(source=JobSource.HIRINGCAFE, external_id="hc", apply_url=mail, url=mail)
    )
    await upsert_job_from_source(
        db, posting(ats_provider=AtsProvider.GREENHOUSE, ats_job_id="gh-1")
    )
    assert job.ats_job_id == "gh-1"
    assert job.apply_url == "https://boards.greenhouse.io/acme/jobs/1"


async def test_an_ats_sighting_keeps_a_company_apply_link(db: AsyncSession) -> None:
    own = "https://acme.example/careers/backend"
    job = await upsert_job_from_source(
        db, posting(source=JobSource.MANUAL, external_id="m", apply_url=own, url=own)
    )
    await upsert_job_from_source(
        db, posting(ats_provider=AtsProvider.GREENHOUSE, ats_job_id="gh-1")
    )
    assert (job.ats_job_id, job.apply_url) == ("gh-1", own)


async def test_a_listing_follows_the_job_its_ats_id_points_at(db: AsyncSession) -> None:
    unlinked = await upsert_job_from_source(
        db, posting(title="Backend Eng", source=JobSource.HIRINGCAFE, external_id="hc")
    )
    linked = await upsert_job_from_source(
        db, posting(ats_provider=AtsProvider.GREENHOUSE, ats_job_id="gh-1")
    )

    resighted = posting(
        title="Backend Eng",
        source=JobSource.HIRINGCAFE,
        external_id="hc",
        ats_provider=AtsProvider.GREENHOUSE,
        ats_job_id="gh-1",
    )
    assert (await upsert_job_from_source(db, resighted)).id == linked.id
    assert await sources_of(db, linked) == {JobSource.GREENHOUSE: "1", JobSource.HIRINGCAFE: "hc"}
    assert await sources_of(db, unlinked) == {}


async def test_a_listing_edited_on_its_platform_stays_the_same_job(db: AsyncSession) -> None:
    job = await upsert_job_from_source(db, posting(source=JobSource.LINKEDIN, external_id="li"))
    edited = posting(title="Backend Engineer II", source=JobSource.LINKEDIN, external_id="li")

    assert (await upsert_job_from_source(db, edited)).id == job.id
    assert await count(db, Job) == 1
    assert await sources_of(db, job) == {JobSource.LINKEDIN: "li"}


async def test_different_roles_stay_separate(db: AsyncSession) -> None:
    backend = await upsert_job_from_source(db, posting())
    frontend = await upsert_job_from_source(db, posting(title="Frontend Engineer", external_id="2"))
    elsewhere = await upsert_job_from_source(db, posting(location="Berlin", external_id="3"))

    assert len({backend.id, frontend.id, elsewhere.id}) == 3
    assert backend.company_id == frontend.company_id == elsewhere.company_id


async def test_external_ids_are_scoped_to_their_platform(db: AsyncSession) -> None:
    first = await upsert_job_from_source(db, posting(source=JobSource.LINKEDIN, external_id="7"))
    second = await upsert_job_from_source(
        db, posting(title="Data Engineer", source=JobSource.INDEED, external_id="7")
    )
    assert first.id != second.id
    assert await count(db, JobSourceRecord) == 2


async def test_later_sightings_fill_gaps_but_never_overwrite(db: AsyncSession) -> None:
    job = await upsert_job_from_source(db, posting(description=None))
    posted = datetime(2026, 10, 1, tzinfo=UTC)

    await upsert_job_from_source(
        db, posting(source=JobSource.LINKEDIN, description="Build APIs", posted_at=posted)
    )
    await upsert_job_from_source(
        db, posting(source=JobSource.INDEED, description="Something else", posted_at=LONG_AGO)
    )

    await db.refresh(job)
    assert (job.description, job.posted_at) == ("Build APIs", posted)


async def test_resighting_refreshes_the_source_record(db: AsyncSession) -> None:
    job = await upsert_job_from_source(db, posting(raw={"v": 1}))
    await db.execute(update(JobSourceRecord).values(seen_at=LONG_AGO))

    await upsert_job_from_source(db, posting(url="https://acme.example/jobs/1", raw={"v": 2}))

    row = (
        await db.execute(
            select(JobSourceRecord.url, JobSourceRecord.raw, JobSourceRecord.seen_at).where(
                JobSourceRecord.job_id == job.id
            )
        )
    ).one()
    assert row.url == "https://acme.example/jobs/1"
    assert row.raw == {"v": 2}
    assert row.seen_at > LONG_AGO


async def test_a_full_description_replaces_an_earlier_teaser(db: AsyncSession) -> None:
    job = await upsert_job_from_source(db, posting(description="Apply now."))
    again = await upsert_job_from_source(db, posting(description=DESCRIPTION))
    assert again.id == job.id
    assert (again.description, again.description_source) == (DESCRIPTION, DescriptionSource.ALERT)
    # Never the other way round.
    await upsert_job_from_source(db, posting(description="Apply now."))
    assert again.description == DESCRIPTION


async def test_an_adzuna_snippet_is_stored_as_a_snippet_and_not_described(
    db: AsyncSession,
) -> None:
    teaser = ("You will build backend services in Python and ship small changes. " * 7)[:480] + "…"
    job = await upsert_job_from_source(
        db, posting(source=JobSource.ADZUNA, external_id="az-1", description=teaser)
    )
    assert (job.description, job.description_source) == (teaser, DescriptionSource.SNIPPET)
    assert not job.has_description
    assert await db.scalar(select(Job.id).where(Job.id == job.id, described())) is None

    again = await upsert_job_from_source(db, posting(description=DESCRIPTION))
    assert again.id == job.id
    assert (again.description, again.description_source) == (DESCRIPTION, DescriptionSource.ALERT)
    assert again.has_description
    assert await db.scalar(select(Job.id).where(Job.id == job.id, described())) == job.id


async def test_a_role_posted_again_after_closing_is_a_new_job(db: AsyncSession) -> None:
    old = await upsert_job_from_source(db, posting(source=JobSource.LINKEDIN, external_id="li-1"))
    old.closed_at = datetime.now(UTC)
    await db.flush()

    new = await upsert_job_from_source(db, posting(source=JobSource.LINKEDIN, external_id="li-2"))

    assert new.id != old.id
    assert new.role_key == old.role_key == posting().dedupe_key
    assert new.dedupe_key == posting().dedupe_key
    assert old.dedupe_key == f"{posting().dedupe_key[:55]}~{old.id.hex[:8]}"
    assert len(old.dedupe_key) == 64
    [found] = [e for e in await events_for(db, new.id) if e.kind == "discovered"]
    assert found.payload["repost_of"] == str(old.id)
    # The old listing still finds the old job.
    again = await upsert_job_from_source(db, posting(source=JobSource.LINKEDIN, external_id="li-1"))
    assert again.id == old.id


async def test_a_new_ats_listing_of_the_same_role_is_a_new_job(db: AsyncSession) -> None:
    def listed(ats_id: str) -> JobPosting:
        return posting(ats_provider=AtsProvider.GREENHOUSE, ats_job_id=ats_id, external_id=ats_id)

    old = await upsert_job_from_source(db, listed("1"))
    same = await upsert_job_from_source(db, listed("1"))
    new = await upsert_job_from_source(db, listed("2"))

    assert same.id == old.id
    assert new.id != old.id
    assert (new.ats_job_id, new.role_key) == ("2", old.role_key)
    # An alert naming the role, with no listing id of its own, goes to the current posting.
    alert = posting(source=JobSource.LINKEDIN, external_id="li-9")
    assert (await upsert_job_from_source(db, alert)).id == new.id


async def test_a_sighting_with_the_same_apply_url_finds_a_job_with_a_stale_location(
    db: AsyncSession,
) -> None:
    url = "https://jobs.lever.co/acme/4f1c2d"
    old = await upsert_job_from_source(
        db, posting(location="Remote - US", apply_url=url, source=JobSource.LEVER, external_id="a")
    )
    app = await make_application(db, old, ApplicationStatus.SUBMITTED)

    seen = posting(
        location="Remote",
        apply_url=f"{url}/?utm_source=alert",
        source=JobSource.LINKEDIN,
        external_id="li-5",
    )
    assert seen.dedupe_key != old.dedupe_key
    assert (await find_job(db, seen)) is old
    assert (await upsert_job_from_source(db, seen)).id == old.id
    assert await count(db, Job) == 1
    held = select(Application.id).where(Application.job_id == old.id, holds_job())
    assert list(await db.scalars(held)) == [app.id]


async def test_a_sighting_of_a_shared_careers_page_matches_no_job(db: AsyncSession) -> None:
    page = "https://acme.example/careers"
    for title in ("Data Engineer", "Backend Engineer"):
        await upsert_job_from_source(
            db, posting(title=title, location="Austin", apply_url=page, external_id=title)
        )
    seen = posting(location="Remote", apply_url=page, source=JobSource.LINKEDIN, external_id="li")
    assert await find_job(db, seen) is None


async def test_a_sighting_with_another_ats_id_is_not_merged_by_its_url(db: AsyncSession) -> None:
    url = "https://jobs.lever.co/acme/shared"
    old = await upsert_job_from_source(
        db,
        posting(location="Austin", apply_url=url, ats_provider=AtsProvider.LEVER, ats_job_id="L-1"),
    )
    seen = posting(
        apply_url=url, ats_provider=AtsProvider.LEVER, ats_job_id="L-2", external_id="L-2"
    )
    assert await find_job(db, seen) is None
    assert (await upsert_job_from_source(db, seen)).id != old.id


async def test_a_sighting_of_a_site_root_never_matches(db: AsyncSession) -> None:
    for company, root in (("Acme", "https://acme.example"), ("Beta", "https://beta.example/")):
        await upsert_job_from_source(
            db, posting(company_name=company, location="Austin", apply_url=root, external_id=root)
        )
        seen = posting(
            company_name=company, apply_url=root, source=JobSource.LINKEDIN, external_id=company
        )
        assert await find_job(db, seen) is None


async def test_a_sighting_linking_to_its_email_matches_no_job(db: AsyncSession) -> None:
    # Jobs read from an email with no link of their own point at the message; the fragment
    # holding its id is all that tells two of them apart.
    mail = "https://mail.google.com/mail/u/0/#all/"
    await upsert_job_from_source(
        db, posting(location="Austin", apply_url=f"{mail}a1", url=f"{mail}a1", external_id="a1")
    )
    seen = posting(apply_url=f"{mail}b2", source=JobSource.HIRINGCAFE, external_id="b2")
    assert await find_job(db, seen) is None
    fragment = "https://acme.example/jobs/123#apply"
    await upsert_job_from_source(
        db, posting(title="Data Engineer", location="Austin", apply_url=fragment, external_id="f")
    )
    seen = posting(title="Data Engineer", apply_url=fragment, source=JobSource.LINKEDIN)
    assert await find_job(db, seen) is None


async def test_a_sighting_of_a_careers_page_with_one_job_behind_it_matches_no_job(
    db: AsyncSession,
) -> None:
    for page in ("https://acme.example/careers", "https://acme.example/en/careers"):
        await upsert_job_from_source(
            db, posting(location="Austin", apply_url=page, external_id=page)
        )
        seen = posting(location=page, apply_url=page, source=JobSource.LINKEDIN, external_id=page)
        assert await find_job(db, seen) is None
    # The stored page doesn't name the listing the new link does.
    listed = posting(
        location="NYC",
        apply_url="https://acme.example/careers?gh_jid=5",
        source=JobSource.LINKEDIN,
        external_id="li",
    )
    assert await find_job(db, listed) is None


async def test_a_sighting_of_a_listing_with_an_id_in_its_path_matches(db: AsyncSession) -> None:
    for i, url in enumerate(
        (
            "https://acme.wd5.myworkdayjobs.com/en-US/Careers/job/Austin/Backend-Engineer_R12345",
            "https://acme.example/jobs/5e0c1a7b-9f2d-4c3e-8a6b-1d2e3f4a5b6c",
            "https://acme.example/careers/backend?gh_jid=77",
            "https://careers-acme.icims.com/jobs/4321/backend-engineer/job",
            "https://jobs.lever.co/acme/5e0c1a7b-9f2d-4c3e-8a6b-1d2e3f4a5b6d/apply",
            "https://jobs.ashbyhq.com/acme/5e0c1a7b-9f2d-4c3e-8a6b-1d2e3f4a5b6e/application",
        )
    ):
        title = f"Engineer {i}"
        old = await upsert_job_from_source(
            db, posting(title=title, location="Austin", apply_url=url, external_id=url)
        )
        seen = posting(title=title, apply_url=url, source=JobSource.LINKEDIN, external_id=url)
        assert await find_job(db, seen) is old


async def test_an_insert_conflict_returns_the_job_holding_the_key(db: AsyncSession) -> None:
    url = "https://jobs.lever.co/acme/123"
    closed = await upsert_job_from_source(
        db, posting(location="Austin", apply_url=url, external_id="old")
    )
    closed.closed_at = datetime.now(UTC)
    holder = await upsert_job_from_source(
        db, posting(apply_url="https://acme.example/jobs/9", external_id="holder")
    )
    seen = posting(apply_url=url, source=JobSource.LINKEDIN, external_id="li")
    company = await upsert_company(db, seen.company_name)

    assert (await _insert_job(db, company, seen)).id == holder.id
