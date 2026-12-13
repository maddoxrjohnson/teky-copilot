import argparse
import json
import shutil
import stat
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
import yaml
from pydantic import SecretStr
from sqlalchemy import func, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from teky.apply.profile import BankAnswer, load_profile
from teky.cli import _carry_import
from teky.config import Settings
from teky.db.base import Base
from teky.db.models import Application, AtsAccount, Company, Event, Job, JobSourceRecord
from teky.domain.applications import ApplicationOutcome, ApplicationStatus
from teky.domain.enums import ApplicationChannel, AtsProvider, EntityType, JobSource
from teky.ingest.tokens import TokenCipher
from teky.preferences import load_preferences
from teky.services import carry_over
from teky.services.carry_over import CarryOverError
from teky.services.events import record_event
from teky.services.jobs import upsert_company, upsert_job_from_source
from tests.factories import make_application, posting

pytestmark = pytest.mark.db

DAY = datetime(2026, 9, 1, 12, tzinfo=UTC)
KEY = "the carry-over test key, new install"
OLD_KEY = "the carry-over test key, old install"


@pytest.fixture
def keyed(settings: Settings, tmp_path: Path) -> Settings:
    return settings.model_copy(
        update={
            "secret_key": SecretStr(KEY),
            "previous_secret_key": None,
            "profile_path": shutil.copy(settings.profile_path, tmp_path / "profile.yaml"),
            "preferences_path": shutil.copy(settings.preferences_path, tmp_path / "prefs.yaml"),
        }
    )


@pytest.fixture
def old(keyed: Settings) -> Settings:
    return keyed.model_copy(update={"secret_key": SecretStr(OLD_KEY)})


async def wipe(db: AsyncSession) -> None:
    tables = ", ".join(t.name for t in Base.metadata.sorted_tables)
    await db.execute(text(f"truncate {tables} cascade"))
    db.expunge_all()


async def sent_app(
    db: AsyncSession,
    *,
    company: str = "Acme",
    title: str = "Backend Engineer",
    location: str = "Remote",
    apply_url: str = "https://boards.greenhouse.io/acme/jobs/77",
    source: JobSource = JobSource.GREENHOUSE,
    external_id: str = "77",
    status: ApplicationStatus = ApplicationStatus.SUBMITTED,
    outcome: ApplicationOutcome = ApplicationOutcome.NONE,
    applied_at: datetime | None = DAY,
    practice: bool = False,
    ats_job_id: str | None = None,
    job_made: datetime | None = None,
) -> Application:
    job = await upsert_job_from_source(
        db,
        posting(
            company_name=company,
            title=title,
            location=location,
            apply_url=apply_url,
            url=apply_url,
            source=source,
            external_id=external_id,
            ats_provider=AtsProvider.GREENHOUSE if ats_job_id else None,
            ats_job_id=ats_job_id,
        ),
    )
    if job_made is not None:
        job.created_at = job_made
    app = Application(
        job_id=job.id,
        status=status,
        channel=ApplicationChannel.ATS,
        applied_at=applied_at,
        submitted_at=applied_at,
        outcome=outcome,
        practice=practice,
    )
    db.add(app)
    await db.flush()
    return app


async def account(
    db: AsyncSession,
    settings: Settings,
    tenant: str,
    password: str,
    *,
    email: str = "sam@example.com",
    verified: datetime | None = None,
    used: datetime | None = None,
    link_opened: datetime | None = None,
    created: datetime = DAY,
) -> None:
    db.add(
        AtsAccount(
            tenant=tenant,
            provider=AtsProvider.WORKDAY,
            email=email,
            encrypted_password=TokenCipher(settings).encrypt(password),
            verified_at=verified,
            last_used_at=used,
            link_opened_at=link_opened,
            created_at=created,
        )
    )
    await db.flush()


async def export(db: AsyncSession, settings: Settings, tmp_path: Path, label: str) -> Path:
    bundle, _ = await carry_over.export_bundle(db, settings, label)
    path = tmp_path / f"{label}.json"
    carry_over.write_bundle(path, bundle)
    return path


async def carry(
    db: AsyncSession,
    settings: Settings,
    *paths: Path,
    key: str | None = None,
    head: str | None = None,
) -> tuple[carry_over.Report, carry_over.Applied]:
    bundles = [carry_over.read_bundle(p) for p in paths]
    plan, report = carry_over.merge(bundles, [carry_over.unlock(b, settings, key) for b in bundles])
    done = await carry_over.apply_plan(
        db, plan, TokenCipher(settings), head=head or carry_over.alembic_head()
    )
    return report, done


async def count(db: AsyncSession, model: type[Base]) -> int:
    return int(await db.scalar(select(func.count()).select_from(model)) or 0)


def bundle_file(tmp_path: Path, label: str, **parts: Any) -> Path:
    data = {
        "version": 1,
        "label": label,
        "made_at": DAY.isoformat(),
        "revision": carry_over.alembic_head(),
        "key_fingerprint": carry_over.key_fingerprint(KEY),
        "applications": [],
        "ats_accounts": [],
        "watchlist": [],
        "answers": [],
        "feeds": [],
    } | parts
    path = tmp_path / f"{label}.json"
    path.write_text(json.dumps(data))
    return path


async def test_a_round_trip_carries_the_sent_application_its_job_and_events(
    db: AsyncSession, keyed: Settings, tmp_path: Path
) -> None:
    app = await sent_app(db, outcome=ApplicationOutcome.INTERVIEW)
    record_event(db, EntityType.APPLICATION, app.id, "interview", {"kind": "phone_screen"})
    await account(db, keyed, "acme.wd1.myworkdayjobs.com", "hunter2-secret", verified=DAY)
    watched = await upsert_company(db, "Initech", ats_provider=AtsProvider.LEVER)
    watched.watched, watched.watch_source, watched.ats_slug = True, "user", "initech"
    await db.flush()
    path = await export(db, keyed, tmp_path, "hosted")

    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert "hunter2-secret" not in path.read_text()
    await wipe(db)
    report, done = await carry(db, keyed, path)

    got = await db.get(Application, app.id)
    assert got is not None
    assert (got.status, got.outcome, got.applied_at) == (
        ApplicationStatus.SUBMITTED,
        ApplicationOutcome.INTERVIEW,
        DAY,
    )
    job = await db.get(Job, got.job_id)
    assert job is not None
    assert job.apply_url == "https://boards.greenhouse.io/acme/jobs/77"
    sources = list(
        await db.scalars(select(JobSourceRecord).where(JobSourceRecord.job_id == job.id))
    )
    assert [(s.source, s.external_id) for s in sources] == [(JobSource.GREENHOUSE, "77")]
    events = list(await db.scalars(select(Event).where(Event.entity_id == app.id)))
    assert [(e.entity_type, e.kind, e.payload) for e in events] == [
        ("application", "interview", {"kind": "phone_screen"})
    ]
    initech = await db.scalar(select(Company).where(Company.normalized_name == "initech"))
    assert initech is not None
    assert (initech.watched, initech.watch_source, initech.ats_slug) == (True, "user", "initech")
    stored = await db.scalar(select(AtsAccount))
    assert stored is not None
    assert TokenCipher(keyed).decrypt(stored.encrypted_password) == "hunter2-secret"
    assert (done.applications, done.events, done.accounts) == (1, 1, 1)
    assert not any("hunter2" in line for line in report.lines() + done.lines())


async def test_only_applications_that_reached_the_company_are_carried(
    db: AsyncSession, keyed: Settings, tmp_path: Path
) -> None:
    withdrawn = await sent_app(
        db,
        status=ApplicationStatus.WITHDRAWN,
        outcome=ApplicationOutcome.INTERVIEW,
        applied_at=None,
    )
    await make_application(db, status=ApplicationStatus.REJECTED)
    await sent_app(db, company="Globex", external_id="9", practice=True)

    bundle, _ = await carry_over.export_bundle(db, keyed, "hosted")

    assert [e["application"]["id"] for e in bundle["applications"]] == [str(withdrawn.id)]


async def test_a_bundle_from_another_key_is_re_encrypted_with_this_one(
    db: AsyncSession, keyed: Settings, old: Settings, tmp_path: Path
) -> None:
    await account(db, old, "acme.wd1.myworkdayjobs.com", "old-install-pw")
    path = await export(db, old, tmp_path, "local")
    await wipe(db)

    with pytest.raises(CarryOverError, match="--source-key-file"):
        await carry(db, keyed, path)
    with pytest.raises(CarryOverError, match="key file"):
        await carry(db, keyed, path, key="some other long passphrase")
    await carry(db, keyed, path, key=OLD_KEY)

    stored = await db.scalar(select(AtsAccount))
    assert stored is not None
    assert TokenCipher(keyed).decrypt(stored.encrypted_password) == "old-install-pw"


async def test_one_job_in_two_bundles_keeps_one_application(
    db: AsyncSession, keyed: Settings, tmp_path: Path
) -> None:
    hosted_acme = await sent_app(db, applied_at=DAY)
    record_event(db, EntityType.APPLICATION, hosted_acme.id, "confirmed", {})
    hosted_globex = await sent_app(
        db,
        company="Globex",
        title="Data Engineer",
        apply_url="https://boards.greenhouse.io/globex/jobs/2",
        external_id="g-1",
        applied_at=DAY,
    )
    hosted = await export(db, keyed, tmp_path, "hosted")
    await wipe(db)
    # The local copy of the Acme job kept a stale location and came in from another source, so
    # only its apply URL ties it to the hosted one; it holds the interview.
    local_acme = await sent_app(
        db,
        location="Austin, TX",
        source=JobSource.LEVER,
        external_id="lever-77",
        outcome=ApplicationOutcome.INTERVIEW,
        applied_at=DAY + timedelta(days=1),
    )
    local_globex = await sent_app(
        db,
        company="Globex",
        title="Data Engineer",
        location="Denver",
        external_id="g-1",
        apply_url="https://boards.greenhouse.io/globex/jobs/1",
        applied_at=DAY + timedelta(days=2),
    )
    local = await export(db, keyed, tmp_path, "local")
    await wipe(db)

    report, _ = await carry(db, keyed, hosted, local)

    kept = set(await db.scalars(select(Application.id)))
    assert kept == {local_acme.id, hosted_globex.id}
    dropped = {(d.company, d.kept_id, d.dropped_id) for d in report.dropped}
    assert dropped == {
        ("Acme", str(local_acme.id), str(hosted_acme.id)),
        ("Globex", str(hosted_globex.id), str(local_globex.id)),
    }
    assert await count(db, Job) == 2
    # The dropped copy's sightings move to the kept job; its events are only listed.
    acme_sources = await db.scalars(
        select(JobSourceRecord.external_id).where(
            JobSourceRecord.job_id
            == select(Application.job_id).where(Application.id == local_acme.id).scalar_subquery()
        )
    )
    assert set(acme_sources) == {"lever-77", "77"}
    [acme_dropped] = [d for d in report.dropped if d.company == "Acme"]
    assert [kind for kind, _ in acme_dropped.events] == ["confirmed"]
    assert await count(db, Event) == 0


async def test_a_repost_under_the_same_key_is_a_job_of_its_own(
    db: AsyncSession, keyed: Settings, tmp_path: Path
) -> None:
    newer = await sent_app(
        db,
        apply_url="https://boards.greenhouse.io/acme/jobs/222",
        external_id="222",
        ats_job_id="222",
        applied_at=DAY + timedelta(days=60),
    )
    hosted = await export(db, keyed, tmp_path, "hosted")
    await wipe(db)
    older = await sent_app(
        db,
        apply_url="https://boards.greenhouse.io/acme/jobs/111",
        external_id="111",
        ats_job_id="111",
        applied_at=DAY,
        job_made=DAY - timedelta(days=30),
    )
    local = await export(db, keyed, tmp_path, "local")
    await wipe(db)

    report, _ = await carry(db, keyed, hosted, local)

    assert report.dropped == []
    jobs = {a.id: await db.get(Job, a.job_id) for a in await db.scalars(select(Application))}
    old_job, new_job = jobs[older.id], jobs[newer.id]
    assert old_job is not None
    assert new_job is not None
    assert old_job.dedupe_key == f"{new_job.dedupe_key[:55]}~{old_job.id.hex[:8]}"


async def test_a_repost_already_in_the_database_is_not_reused(
    db: AsyncSession, keyed: Settings, tmp_path: Path
) -> None:
    newer = await sent_app(
        db,
        apply_url="https://boards.greenhouse.io/acme/jobs/222",
        external_id="222",
        ats_job_id="222",
    )
    hosted = await export(db, keyed, tmp_path, "hosted")
    await wipe(db)
    older = await sent_app(
        db,
        apply_url="https://boards.greenhouse.io/acme/jobs/111",
        external_id="111",
        ats_job_id="111",
        job_made=DAY - timedelta(days=30),
    )
    local = await export(db, keyed, tmp_path, "local")
    await wipe(db)

    await carry(db, keyed, hosted)
    await carry(db, keyed, local)

    old_app, new_app = await db.get(Application, older.id), await db.get(Application, newer.id)
    assert old_app is not None
    assert new_app is not None
    assert old_app.job_id != new_app.job_id
    old_job = await db.get(Job, old_app.job_id)
    assert old_job is not None
    assert old_job.dedupe_key.endswith(f"~{old_job.id.hex[:8]}")


async def test_a_job_matching_several_in_the_other_bundle_merges_none(
    db: AsyncSession, keyed: Settings, tmp_path: Path
) -> None:
    hosted_app = await sent_app(
        db,
        apply_url="https://jobs.lever.co/acme/h-1",
        source=JobSource.LEVER,
        external_id="L-1",
        outcome=ApplicationOutcome.REJECTED,
    )
    hosted = await export(db, keyed, tmp_path, "hosted")
    await wipe(db)
    # One shares the hosted job's Lever listing, the other its company, title and location.
    by_source = await sent_app(
        db,
        title="Backend Engineer II",
        apply_url="https://jobs.lever.co/acme/p-1",
        source=JobSource.LEVER,
        external_id="L-1",
    )
    by_key = await sent_app(
        db, apply_url="https://boards.greenhouse.io/acme/jobs/5", external_id="5"
    )
    local = await export(db, keyed, tmp_path, "local")
    await wipe(db)

    report, _ = await carry(db, keyed, hosted, local)

    assert set(await db.scalars(select(Application.id))) == {hosted_app.id, by_source.id, by_key.id}
    assert report.dropped == []
    assert [a.title for a in report.ambiguous] == ["Backend Engineer"]
    # The Lever listing can sit on one job only; the other keeps its own job anyway.
    assert await count(db, Job) == 3
    assert [(s.external_id, s.job_id) for s in report.shared_sources] == [
        ("L-1", str(hosted_app.job_id))
    ]


async def test_a_re_application_only_one_bundle_holds_is_kept(
    db: AsyncSession, keyed: Settings, tmp_path: Path
) -> None:
    first = await sent_app(db, status=ApplicationStatus.WITHDRAWN)
    again = Application(
        job_id=first.job_id,
        status=ApplicationStatus.SUBMITTED,
        channel=ApplicationChannel.ATS,
        applied_at=DAY + timedelta(days=9),
    )
    db.add(again)
    await db.flush()
    hosted = await export(db, keyed, tmp_path, "hosted")
    await wipe(db)
    local_first = await sent_app(
        db, status=ApplicationStatus.WITHDRAWN, outcome=ApplicationOutcome.REJECTED
    )
    await db.execute(
        update(Application).where(Application.id == local_first.id).values(id=first.id)
    )
    local = await export(db, keyed, tmp_path, "local")
    await wipe(db)

    report, _ = await carry(db, keyed, hosted, local)

    rows = {a.id: a for a in await db.scalars(select(Application))}
    assert set(rows) == {first.id, again.id}
    assert rows[first.id].outcome == ApplicationOutcome.REJECTED
    assert rows[again.id].job_id == rows[first.id].job_id
    assert [(d.kept_label, d.dropped_id) for d in report.dropped] == [("local", str(first.id))]


async def test_two_sent_applications_to_one_job_in_one_bundle_are_both_kept(
    db: AsyncSession, keyed: Settings, tmp_path: Path
) -> None:
    first = await sent_app(db, status=ApplicationStatus.WITHDRAWN)
    second = Application(
        job_id=first.job_id,
        status=ApplicationStatus.SUBMITTED,
        channel=ApplicationChannel.ATS,
        applied_at=DAY + timedelta(days=9),
    )
    db.add(second)
    await db.flush()
    path = await export(db, keyed, tmp_path, "hosted")
    await wipe(db)

    await carry(db, keyed, path)

    assert set(await db.scalars(select(Application.id))) == {first.id, second.id}
    assert await count(db, Job) == 1


async def test_accounts_keep_the_newest_and_merge_the_same_credentials(
    db: AsyncSession, keyed: Settings, tmp_path: Path
) -> None:
    await account(db, keyed, "same.wd1.myworkdayjobs.com", "shared-pw", verified=DAY + timedelta(1))
    await account(db, keyed, "split.wd5.myworkdayjobs.com", "hosted-pw", used=DAY)
    hosted = await export(db, keyed, tmp_path, "hosted")
    await wipe(db)
    await account(
        db,
        keyed,
        "same.wd1.myworkdayjobs.com",
        "shared-pw",
        verified=DAY,
        used=DAY + timedelta(3),
        created=DAY - timedelta(5),
    )
    await account(
        db,
        keyed,
        "split.wd5.myworkdayjobs.com",
        "local-pw",
        email="sam.other@example.com",
        used=DAY + timedelta(1),
    )
    local = await export(db, keyed, tmp_path, "local")
    await wipe(db)

    report, _ = await carry(db, keyed, hosted, local)

    rows = {a.tenant: a for a in await db.scalars(select(AtsAccount))}
    same = rows["same.wd1.myworkdayjobs.com"]
    assert (same.verified_at, same.last_used_at, same.created_at) == (
        DAY,
        DAY + timedelta(3),
        DAY - timedelta(5),
    )
    split = rows["split.wd5.myworkdayjobs.com"]
    assert split.email == "sam.other@example.com"
    assert TokenCipher(keyed).decrypt(split.encrypted_password) == "local-pw"
    assert [(c.tenant, c.kept_label, c.other_email) for c in report.conflicts] == [
        ("split.wd5.myworkdayjobs.com", "local", "sam@example.com")
    ]
    assert not any("-pw" in line for line in report.lines())


async def test_carry_over_keeps_link_opened_at(
    db: AsyncSession, keyed: Settings, tmp_path: Path
) -> None:
    opened = DAY + timedelta(2)
    await account(db, keyed, "acme.wd1.myworkdayjobs.com", "pw-for-acme", link_opened=opened)
    path = await export(db, keyed, tmp_path, "hosted")
    await wipe(db)

    await carry(db, keyed, path)

    stored = await db.scalar(select(AtsAccount))
    assert stored is not None
    assert (stored.verified_at, stored.link_opened_at) == (None, opened)


async def test_carry_over_keeps_a_reset_and_its_stop(
    db: AsyncSession, keyed: Settings, tmp_path: Path
) -> None:
    await account(db, keyed, "acme.wd1.myworkdayjobs.com", "pw-for-acme")
    stored = await db.scalar(select(AtsAccount))
    assert stored is not None
    stored.password_reset_at = DAY + timedelta(2)
    stored.reset_failed_at = DAY + timedelta(3)
    await db.flush()
    path = await export(db, keyed, tmp_path, "hosted")
    await wipe(db)

    await carry(db, keyed, path)

    stored = await db.scalar(select(AtsAccount))
    assert stored is not None
    assert (stored.password_reset_at, stored.reset_failed_at) == (
        DAY + timedelta(2),
        DAY + timedelta(3),
    )


async def test_carry_over_keeps_verify_resent_at(
    db: AsyncSession, keyed: Settings, tmp_path: Path
) -> None:
    await account(db, keyed, "acme.wd1.myworkdayjobs.com", "pw-for-acme")
    stored = await db.scalar(select(AtsAccount))
    assert stored is not None
    stored.verify_resent_at = DAY + timedelta(2)
    await db.flush()
    hosted = await export(db, keyed, tmp_path, "hosted")
    await wipe(db)
    await carry(db, keyed, hosted)
    stored = await db.scalar(select(AtsAccount))
    assert stored is not None
    assert stored.verify_resent_at == DAY + timedelta(2)

    # Another install asked later, even under another password: the day's click is spent.
    stored.verify_resent_at = DAY + timedelta(1)
    await db.flush()
    older = await export(db, keyed, tmp_path, "older")
    await wipe(db)
    await account(db, keyed, "acme.wd1.myworkdayjobs.com", "other-pw")
    stored = await db.scalar(select(AtsAccount))
    assert stored is not None
    stored.verify_resent_at = DAY + timedelta(3)
    await db.flush()
    newer = await export(db, keyed, tmp_path, "newer")
    await wipe(db)

    await carry(db, keyed, older, newer)

    stored = await db.scalar(select(AtsAccount))
    assert stored is not None
    assert stored.verify_resent_at == DAY + timedelta(3)


async def test_carry_over_keeps_register_tried_at(
    db: AsyncSession, keyed: Settings, tmp_path: Path
) -> None:
    await account(db, keyed, "acme.wd1.myworkdayjobs.com", "pw-for-acme")
    stored = await db.scalar(select(AtsAccount))
    assert stored is not None
    stored.register_tried_at = DAY + timedelta(2)
    await db.flush()
    hosted = await export(db, keyed, tmp_path, "hosted")
    await wipe(db)
    await carry(db, keyed, hosted)
    stored = await db.scalar(select(AtsAccount))
    assert stored is not None
    assert stored.register_tried_at == DAY + timedelta(2)

    # Another install asked later, even under another password: the day's Register is spent.
    stored.register_tried_at = DAY + timedelta(1)
    await db.flush()
    older = await export(db, keyed, tmp_path, "older")
    await wipe(db)
    await account(db, keyed, "acme.wd1.myworkdayjobs.com", "other-pw")
    stored = await db.scalar(select(AtsAccount))
    assert stored is not None
    stored.register_tried_at = DAY + timedelta(3)
    await db.flush()
    newer = await export(db, keyed, tmp_path, "newer")
    await wipe(db)

    await carry(db, keyed, older, newer)

    stored = await db.scalar(select(AtsAccount))
    assert stored is not None
    assert stored.register_tried_at == DAY + timedelta(3)


async def test_carry_over_merge_takes_the_latest_link_opened_at(
    db: AsyncSession, keyed: Settings, tmp_path: Path
) -> None:
    await account(
        db, keyed, "acme.wd1.myworkdayjobs.com", "shared-pw", link_opened=DAY + timedelta(4)
    )
    hosted = await export(db, keyed, tmp_path, "hosted")
    await wipe(db)
    await account(
        db, keyed, "acme.wd1.myworkdayjobs.com", "shared-pw", link_opened=DAY + timedelta(1)
    )
    local = await export(db, keyed, tmp_path, "local")
    await wipe(db)

    await carry(db, keyed, hosted, local)

    stored = await db.scalar(select(AtsAccount))
    assert stored is not None
    assert stored.link_opened_at == DAY + timedelta(4)


async def test_carry_over_ranks_an_opened_link_as_newer(
    db: AsyncSession, keyed: Settings, tmp_path: Path
) -> None:
    await account(
        db, keyed, "acme.wd1.myworkdayjobs.com", "opened-pw", link_opened=DAY + timedelta(2)
    )
    hosted = await export(db, keyed, tmp_path, "hosted")
    await wipe(db)
    await account(
        db,
        keyed,
        "acme.wd1.myworkdayjobs.com",
        "bare-pw",
        email="sam.other@example.com",
        created=DAY + timedelta(5),
    )
    local = await export(db, keyed, tmp_path, "local")
    await wipe(db)

    await carry(db, keyed, hosted, local)

    stored = await db.scalar(select(AtsAccount))
    assert stored is not None
    assert TokenCipher(keyed).decrypt(stored.encrypted_password) == "opened-pw"


async def test_the_users_own_watch_choice_wins(
    db: AsyncSession, keyed: Settings, tmp_path: Path
) -> None:
    found = await upsert_company(db, "Initech")
    found.watched, found.watch_source = False, "discovered"
    await db.flush()
    hosted = await export(db, keyed, tmp_path, "hosted")
    await wipe(db)
    mine = await upsert_company(db, "Initech")
    mine.watched, mine.watch_source = True, "user"
    await db.flush()
    local = await export(db, keyed, tmp_path, "local")
    await wipe(db)

    report, _ = await carry(db, keyed, hosted, local)

    initech = await db.scalar(select(Company).where(Company.normalized_name == "initech"))
    assert initech is not None
    assert (initech.watched, initech.watch_source) == (True, "user")
    assert [(w.name, w.kept, w.kept_label) for w in report.watch] == [("Initech", True, "local")]


async def test_a_dry_run_writes_nothing(db: AsyncSession, keyed: Settings, tmp_path: Path) -> None:
    await sent_app(db)
    await account(db, keyed, "acme.wd1.myworkdayjobs.com", "pw-for-acme")
    path = await export(db, keyed, tmp_path, "hosted")
    await wipe(db)

    args = argparse.Namespace(bundles=[path], source_key_file=None, dry_run=True)
    lines = await _carry_import(keyed, args)

    assert lines[-1] == "Dry run: nothing was written."
    assert (await count(db, Application), await count(db, AtsAccount)) == (0, 0)
    path.write_text(json.dumps(json.loads(path.read_text()) | {"revision": "an-older-one"}))
    with pytest.raises(CarryOverError, match="an-older-one"):
        await _carry_import(keyed, args)


async def test_export_refuses_a_password_its_own_key_cant_decrypt(
    db: AsyncSession, keyed: Settings, old: Settings, tmp_path: Path
) -> None:
    await account(db, keyed, "fine.wd1.myworkdayjobs.com", "fine-pw")
    await account(db, old, "lost.wd1.myworkdayjobs.com", "lost-pw")

    with pytest.raises(CarryOverError, match=r"lost\.wd1\.myworkdayjobs\.com"):
        await export(db, keyed, tmp_path, "hosted")
    assert not (tmp_path / "hosted.json").exists()


async def truncate(committed: async_sessionmaker[AsyncSession]) -> None:
    tables = ", ".join(t.name for t in Base.metadata.sorted_tables)
    async with committed() as session, session.begin():
        await session.execute(text(f"truncate {tables} cascade"))


async def test_a_real_import_commits_and_a_failure_partway_writes_nothing(
    committed: async_sessionmaker[AsyncSession],
    keyed: Settings,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with committed() as session, session.begin():
        app = await sent_app(session)
        await account(session, keyed, "acme.wd1.myworkdayjobs.com", "pw-for-acme")
        path = await export(session, keyed, tmp_path, "hosted")
    await truncate(committed)
    args = argparse.Namespace(bundles=[path], source_key_file=None, dry_run=False)

    async def broken(*_: Any) -> None:
        raise RuntimeError("the disk filled up")

    with monkeypatch.context() as patched:
        patched.setattr(carry_over, "_put_job", broken)
        with pytest.raises(RuntimeError):
            await _carry_import(keyed, args)
    async with committed() as session:
        assert (await count(session, Company), await count(session, Application)) == (0, 0)

    await _carry_import(keyed, args)

    async with committed() as session:
        assert await session.get(Application, app.id) is not None
        assert await count(session, AtsAccount) == 1


async def test_importing_again_changes_nothing(
    db: AsyncSession, keyed: Settings, tmp_path: Path
) -> None:
    app = await sent_app(db)
    record_event(db, EntityType.APPLICATION, app.id, "interview", {})
    await account(db, keyed, "acme.wd1.myworkdayjobs.com", "pw-for-acme")
    path = await export(db, keyed, tmp_path, "hosted")
    await wipe(db)

    await carry(db, keyed, path)
    _, again = await carry(db, keyed, path)

    assert (again.applications, again.present_applications, again.jobs, again.events) == (
        0,
        1,
        0,
        0,
    )
    assert again.present_tenants == ["acme.wd1.myworkdayjobs.com"]
    counts = [await count(db, m) for m in (Application, Job, Company, Event, AtsAccount)]
    assert counts == [1, 1, 1, 1, 1]


async def test_refuses_a_database_or_bundle_not_at_head(
    db: AsyncSession, keyed: Settings, tmp_path: Path
) -> None:
    await sent_app(db)
    path = await export(db, keyed, tmp_path, "hosted")
    await wipe(db)

    with pytest.raises(CarryOverError, match="the database is at revision"):
        await carry(db, keyed, path, head="not-the-head")
    stale = json.loads(path.read_text()) | {"revision": "an-older-one"}
    path.write_text(json.dumps(stale))
    with pytest.raises(CarryOverError, match="an-older-one"):
        await carry(db, keyed, path)
    assert await count(db, Application) == 0


def answer(answer: str, *patterns: str, question: str | None = None) -> dict[str, Any]:
    return BankAnswer(patterns=list(patterns), answer=answer, question=question).model_dump()


def test_answers_merge_into_the_profile_with_its_own_winning(
    keyed: Settings, tmp_path: Path
) -> None:
    profile = load_profile(keyed.profile_path)
    mine = BankAnswer(patterns=["Can you start soon?"], answer="Yes", question="start-soon")
    chosen = {"answer_bank": [mine], "ask_each_time": ["sponsorship"]}
    keyed.profile_path.write_text(
        yaml.safe_dump(profile.model_copy(update=chosen).model_dump(mode="json"))
    )
    hosted = bundle_file(
        tmp_path,
        "hosted",
        answers=[
            answer("No", "When can you start?", question="start-soon"),
            answer("A friend", "How did you  hear about us?"),
            # He chose to be asked this one on each form, so a saved answer mustn't override it.
            answer("No", "Will you need sponsorship?", question="sponsorship"),
        ],
        feeds=["simplify_new_grad"],
    )
    local = bundle_file(
        tmp_path,
        "local",
        answers=[answer("LinkedIn", "how did you hear about us?")],
        feeds=["jobicy", "simplify_new_grad"],
    )

    result = carry_over.merge_answers_into_files(
        keyed, [carry_over.read_bundle(hosted), carry_over.read_bundle(local)]
    )

    bank = load_profile(keyed.profile_path).answer_bank
    assert [(a.answer, a.question) for a in bank] == [("Yes", "start-soon"), ("A friend", None)]
    assert [(d.key, d.kept_label, d.other_label) for d in result.differences] == [
        ("start-soon", "profile.yaml", "hosted"),
        ("how did you hear about us?", "hosted", "local"),
    ]
    assert [(a.question, label) for a, label in result.skipped] == [("sponsorship", "hosted")]
    assert load_preferences(keyed.preferences_path).discovery.feeds == [
        "simplify_new_grad",
        "jobicy",
    ]


def test_feeds_already_chosen_are_left_alone(keyed: Settings, tmp_path: Path) -> None:
    prefs = load_preferences(keyed.preferences_path)
    discovery = prefs.discovery.model_copy(update={"feeds": ["vansh_new_grad"]})
    keyed.preferences_path.write_text(
        yaml.safe_dump(prefs.model_copy(update={"discovery": discovery}).model_dump(mode="json"))
    )
    path = bundle_file(tmp_path, "hosted", feeds=["jobicy"])

    result = carry_over.merge_answers_into_files(keyed, [carry_over.read_bundle(path)])

    assert result.feeds is None
    assert load_preferences(keyed.preferences_path).discovery.feeds == ["vansh_new_grad"]


def test_answers_refuse_before_onboarding_wrote_the_files(keyed: Settings, tmp_path: Path) -> None:
    path = bundle_file(tmp_path, "hosted", feeds=["jobicy"])
    keyed.preferences_path.unlink()

    with pytest.raises(CarryOverError, match="onboarding"):
        carry_over.merge_answers_into_files(keyed, [carry_over.read_bundle(path)])


async def test_verify_counts_the_passwords_that_decrypt(
    db: AsyncSession, keyed: Settings, old: Settings
) -> None:
    await account(db, keyed, "good.wd1.myworkdayjobs.com", "good-pw")
    await account(db, old, "lost.wd1.myworkdayjobs.com", "lost-pw")

    assert await carry_over.verify_passwords(db, keyed) == (1, 1)
