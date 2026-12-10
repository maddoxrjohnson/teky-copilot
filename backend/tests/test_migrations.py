import argparse
import asyncio

import pytest
from alembic import command
from sqlalchemy import Enum, make_url, text
from sqlalchemy.dialects import postgresql
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from teky.config import Settings
from teky.db.base import Base
from teky.db.session import create_engine
from tests.database import alembic_config, drop_database, recreate_database

pytestmark = pytest.mark.db


async def test_models_match_the_migrations(engine: AsyncEngine, settings: Settings) -> None:
    await asyncio.to_thread(command.check, alembic_config(str(settings.database_url)))


# alembic check doesn't compare enum labels, so a member added without a migration slips by.
async def test_enum_labels_match_the_models(engine: AsyncEngine) -> None:
    enums = {
        column.type.name: column.type.enums
        for table in Base.metadata.tables.values()
        for column in table.columns
        if isinstance(column.type, Enum)
    }
    async with engine.connect() as conn:
        for name, labels in enums.items():
            stored = await conn.scalar(text(f"select enum_range(null::{name})::text[]"))
            assert stored == labels, name


async def _predicate(conn: AsyncConnection, index_name: str) -> str:
    indexdef = await conn.scalar(
        text("select indexdef from pg_indexes where indexname = :name"), {"name": index_name}
    )
    assert indexdef is not None, index_name
    return str(indexdef).partition(" WHERE ")[2]


# alembic check doesn't compare a partial index's WHERE either. Postgres rewrites a predicate
# its own way, so the model's goes through Postgres too, on a throwaway index, to compare.
async def test_partial_index_predicates_match_the_models(engine: AsyncEngine) -> None:
    partial = [
        index
        for table in Base.metadata.tables.values()
        for index in table.indexes
        if index.dialect_options["postgresql"].get("where") is not None
    ]
    assert partial
    async with engine.connect() as conn, conn.begin():
        for index in partial:
            assert index.table is not None
            assert index.name is not None
            predicate = index.dialect_options["postgresql"]["where"].compile(
                dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True}
            )
            column = next(iter(index.columns)).name
            await conn.execute(
                text(
                    f"create index check_predicate on {index.table.name} ({column}) "
                    f"where {predicate}"
                )
            )
            assert await _predicate(conn, index.name) == await _predicate(
                conn, "check_predicate"
            ), index.name
            await conn.execute(text("drop index check_predicate"))
        await conn.rollback()


async def test_downgrade_and_upgrade_round_trip(settings: Settings) -> None:
    url = make_url(str(settings.database_url))
    scratch = url.set(database=f"{url.database}_migrations").render_as_string(hide_password=False)
    config = alembic_config(scratch)
    await recreate_database(scratch)
    try:
        for revision in ("head", "base", "head"):
            step = command.upgrade if revision == "head" else command.downgrade
            await asyncio.to_thread(step, config, revision)
    finally:
        await drop_database(scratch)


async def test_downgrade_keeps_ats_passwords_unless_told_to_drop_them(settings: Settings) -> None:
    url = make_url(str(settings.database_url))
    scratch = url.set(database=f"{url.database}_migrations").render_as_string(hide_password=False)
    config = alembic_config(scratch)
    await recreate_database(scratch)
    engine = create_engine(scratch)
    try:
        await asyncio.to_thread(command.upgrade, config, "0020")
        async with engine.begin() as conn:
            await conn.execute(
                text(
                    "insert into ats_accounts (tenant, provider, email, encrypted_password) "
                    "values ('acme', 'workday', 'j@example.com', 'secret')"
                )
            )

        with pytest.raises(RuntimeError, match="drop_ats_accounts"):
            await asyncio.to_thread(command.downgrade, config, "0019")
        async with engine.connect() as conn:
            assert await conn.scalar(text("select count(*) from ats_accounts")) == 1

        config.cmd_opts = argparse.Namespace(x=["drop_ats_accounts=1"])
        await asyncio.to_thread(command.downgrade, config, "0019")
        async with engine.connect() as conn:
            assert await conn.scalar(text("select to_regclass('ats_accounts')")) is None
    finally:
        await engine.dispose()
        await drop_database(scratch)


async def test_watched_boards_backfill_and_downgrade(settings: Settings) -> None:
    url = make_url(str(settings.database_url))
    scratch = url.set(database=f"{url.database}_migrations").render_as_string(hide_password=False)
    config = alembic_config(scratch)
    await recreate_database(scratch)
    engine = create_engine(scratch)
    try:
        await asyncio.to_thread(command.upgrade, config, "0021")
        async with engine.begin() as conn:
            await conn.execute(
                text(
                    "insert into companies (id, name, normalized_name, ats_provider, ats_slug) "
                    "values (gen_random_uuid(), 'Lumen', 'lumen', 'greenhouse', 'lumen'), "
                    "(gen_random_uuid(), 'Acme', 'acme', 'other', 'acme'), "
                    "(gen_random_uuid(), 'Basycs', 'basycs', null, null)"
                )
            )
        await asyncio.to_thread(command.upgrade, config, "0022")
        async with engine.connect() as conn:
            rows = (
                await conn.execute(
                    text("select name, watched, watch_source, board_poll_failures from companies")
                )
            ).all()
        assert {r.name: (r.watched, r.watch_source) for r in rows} == {
            "Lumen": (True, "discovered"),
            "Acme": (False, None),
            "Basycs": (False, None),
        }
        assert {r.board_poll_failures for r in rows} == {0}

        await asyncio.to_thread(command.downgrade, config, "0021")
        async with engine.connect() as conn:
            columns = await conn.scalars(
                text(
                    "select column_name from information_schema.columns "
                    "where table_name in ('companies', 'jobs') "
                    "and column_name in ('watched', 'board_seen_at', 'board_missed_polls')"
                )
            )
            assert columns.all() == []
    finally:
        await engine.dispose()
        await drop_database(scratch)


async def test_downgrade_closes_jobs_only_adzuna_links_to(settings: Settings) -> None:
    url = make_url(str(settings.database_url))
    scratch = url.set(database=f"{url.database}_migrations").render_as_string(hide_password=False)
    config = alembic_config(scratch)
    await recreate_database(scratch)
    engine = create_engine(scratch)
    redirect = "https://www.adzuna.com/land/ad/1?se=abc"
    try:
        await asyncio.to_thread(command.upgrade, config, "0023")
        async with engine.begin() as conn:
            company = await conn.scalar(
                text(
                    "insert into companies (name, normalized_name) values ('Acme', 'acme') "
                    "returning id"
                )
            )
            for title, apply_url, sources in (
                ("Adzuna only", redirect, ["adzuna"]),
                ("Also on the board", redirect, ["adzuna", "greenhouse"]),
                ("Linked", "https://boards.greenhouse.io/acme/jobs/1", ["adzuna"]),
            ):
                job = await conn.scalar(
                    text(
                        "insert into jobs (company_id, title, apply_url, dedupe_key, role_key) "
                        "values (:company, :title, :url, :title, :title) returning id"
                    ),
                    {"company": company, "title": title, "url": apply_url},
                )
                for source in sources:
                    await conn.execute(
                        text(
                            "insert into job_sources (job_id, source, external_id, url) "
                            "values (:job, :source, :title, :url)"
                        ),
                        {"job": job, "source": source, "title": title, "url": apply_url},
                    )

        await asyncio.to_thread(command.downgrade, config, "0022")
        async with engine.connect() as conn:
            rows = (await conn.execute(text("select title, closed_at from jobs"))).all()
        assert {r.title: r.closed_at is not None for r in rows} == {
            "Adzuna only": True,
            "Also on the board": False,
            "Linked": False,
        }
    finally:
        await engine.dispose()
        await drop_database(scratch)


async def test_snippet_migration_marks_adzuna_snippets(settings: Settings) -> None:
    url = make_url(str(settings.database_url))
    scratch = url.set(database=f"{url.database}_migrations").render_as_string(hide_password=False)
    config = alembic_config(scratch)
    await recreate_database(scratch)
    engine = create_engine(scratch)
    snippet = "Build backend services in Python and ship small changes. " * 8
    snippet = snippet[:480] + "…"
    cases = {
        "match": {},
        "ats id": {"ats": True},
        "greenhouse only": {"sources": ["greenhouse"]},
        "has application": {"application": True},
        "prefilter rejected": {"rejected": True},
        "long": {"text": snippet[:-1] * 2 + "…"},
        "no ellipsis": {"text": snippet[:-1] + "."},
    }
    try:
        await asyncio.to_thread(command.upgrade, config, "0031")
        async with engine.begin() as conn:
            company = await conn.scalar(
                text(
                    "insert into companies (name, normalized_name) values ('Acme', 'acme') "
                    "returning id"
                )
            )
            for title, case in cases.items():
                job = await conn.scalar(
                    text(
                        "insert into jobs (company_id, title, apply_url, dedupe_key, role_key, "
                        "description, description_source, ats_provider, ats_job_id) "
                        "values (:company, :title, 'https://example.com/x', :title, :title, "
                        ":text, 'alert', :provider, :ats_id) returning id"
                    ),
                    {
                        "company": company,
                        "title": title,
                        "text": case.get("text", snippet),
                        "provider": "greenhouse" if case.get("ats") else None,
                        "ats_id": "1" if case.get("ats") else None,
                    },
                )
                for source in case.get("sources", ["adzuna"]):
                    await conn.execute(
                        text(
                            "insert into job_sources (job_id, source, external_id, url) "
                            "values (:job, :source, :title, 'https://example.com/x')"
                        ),
                        {"job": job, "source": source, "title": title},
                    )
                if case.get("application"):
                    await conn.execute(
                        text("insert into applications (job_id, channel) values (:job, 'ats')"),
                        {"job": job},
                    )
                if case.get("rejected"):
                    await conn.execute(
                        text(
                            "insert into events (entity_type, entity_id, kind, payload) values "
                            "('job', :job, 'fit_scored', "
                            '\'{"score": 0.0, "rejected": "title"}\')'
                        ),
                        {"job": job},
                    )

        await asyncio.to_thread(command.upgrade, config, "head")
        async with engine.connect() as conn:
            rows = (
                await conn.execute(
                    text("select title, description_source, fit_provisional from jobs")
                )
            ).all()
        assert {r.title: (r.description_source, r.fit_provisional) for r in rows} == {
            title: ("snippet", True) if title == "match" else ("alert", False) for title in cases
        }

        await asyncio.to_thread(command.downgrade, config, "0031")
        async with engine.connect() as conn:
            sources = set(await conn.scalars(text("select description_source from jobs")))
        assert sources == {"alert"}
    finally:
        await engine.dispose()
        await drop_database(scratch)


async def test_feeds_downgrade_closes_jobs_only_a_feed_links_to(settings: Settings) -> None:
    url = make_url(str(settings.database_url))
    scratch = url.set(database=f"{url.database}_migrations").render_as_string(hide_password=False)
    config = alembic_config(scratch)
    await recreate_database(scratch)
    engine = create_engine(scratch)
    link = "https://careers.example.com/jobs/1"
    try:
        await asyncio.to_thread(command.upgrade, config, "0028")
        async with engine.begin() as conn:
            company = await conn.scalar(
                text(
                    "insert into companies (name, normalized_name) values ('Acme', 'acme') "
                    "returning id"
                )
            )
            await conn.execute(text("insert into feed_cursors (name) values ('simplify_new_grad')"))
            for title, ats_job_id, sources in (
                ("Feed only", None, ["aggregator"]),
                ("Also from an alert", None, ["aggregator", "linkedin"]),
                ("Linked", "1", ["aggregator"]),
            ):
                job = await conn.scalar(
                    text(
                        "insert into jobs (company_id, title, apply_url, dedupe_key, role_key, "
                        "ats_job_id) values (:company, :title, :url, :title, :title, :id) "
                        "returning id"
                    ),
                    {"company": company, "title": title, "url": link, "id": ats_job_id},
                )
                for source in sources:
                    await conn.execute(
                        text(
                            "insert into job_sources (job_id, source, external_id, url) "
                            "values (:job, :source, :title, :url)"
                        ),
                        {"job": job, "source": source, "title": title, "url": link},
                    )

        await asyncio.to_thread(command.downgrade, config, "0027")
        async with engine.connect() as conn:
            rows = (await conn.execute(text("select title, closed_at from jobs"))).all()
            sources = (await conn.scalars(text("select source::text from job_sources"))).all()
            table = await conn.scalar(text("select to_regclass('feed_cursors')"))
        assert {r.title: r.closed_at is not None for r in rows} == {
            "Feed only": True,
            "Also from an alert": False,
            "Linked": False,
        }
        assert sources == ["linkedin"]
        assert table is None
    finally:
        await engine.dispose()
        await drop_database(scratch)


async def test_enterprise_ats_downgrade_turns_them_into_other(settings: Settings) -> None:
    url = make_url(str(settings.database_url))
    scratch = url.set(database=f"{url.database}_migrations").render_as_string(hide_password=False)
    config = alembic_config(scratch)
    await recreate_database(scratch)
    engine = create_engine(scratch)
    try:
        await asyncio.to_thread(command.upgrade, config, "0024")
        async with engine.begin() as conn:
            company = await conn.scalar(
                text(
                    "insert into companies (name, normalized_name, ats_provider, ats_slug) "
                    "values ('Acme', 'acme', 'icims', 'careers-acme') returning id"
                )
            )
            job = await conn.scalar(
                text(
                    "insert into jobs (company_id, title, apply_url, dedupe_key, role_key, "
                    "ats_provider, ats_job_id) values (:company, 'Analyst', "
                    "'https://careers-acme.icims.com/jobs/1/analyst/job', 'a', 'a', 'icims', "
                    "'careers-acme:1') returning id"
                ),
                {"company": company},
            )
            for source in ("icims", "greenhouse"):
                await conn.execute(
                    text(
                        "insert into job_sources (job_id, source, external_id, url) "
                        "values (:job, :source, '1', 'https://careers-acme.icims.com/')"
                    ),
                    {"job": job, "source": source},
                )
            await conn.execute(
                text("insert into ingested_emails (gmail_id, source) values ('m1', 'taleo')")
            )

        await asyncio.to_thread(command.downgrade, config, "0023")
        async with engine.connect() as conn:
            assert await conn.scalar(text("select ats_provider::text from companies")) == "other"
            assert await conn.scalar(text("select ats_provider::text from jobs")) == "other"
            sources = await conn.scalars(text("select source::text from job_sources"))
            assert sources.all() == ["greenhouse"]
            assert await conn.scalar(text("select source from ingested_emails")) is None
            labels = await conn.scalar(text("select enum_range(null::ats_provider)::text[]"))
            assert "icims" not in labels
    finally:
        await engine.dispose()
        await drop_database(scratch)


async def test_resume_mode_upgrade_defaults_and_downgrade(settings: Settings) -> None:
    url = make_url(str(settings.database_url))
    scratch = url.set(database=f"{url.database}_migrations").render_as_string(hide_password=False)
    config = alembic_config(scratch)
    await recreate_database(scratch)
    engine = create_engine(scratch)
    try:
        await asyncio.to_thread(command.upgrade, config, "0024")
        async with engine.begin() as conn:
            await conn.execute(
                text("insert into resume_versions (tex_source) values ('\\documentclass')")
            )
        await asyncio.to_thread(command.upgrade, config, "0025")
        async with engine.connect() as conn:
            assert await conn.scalar(text("select original from resume_versions")) is False
            labels = await conn.scalar(text("select enum_range(null::resume_mode)::text[]"))
            assert labels == ["as_is", "tailored"]

        await asyncio.to_thread(command.downgrade, config, "0024")
        async with engine.connect() as conn:
            columns = await conn.scalars(
                text(
                    "select column_name from information_schema.columns "
                    "where (table_name, column_name) in "
                    "(('applications', 'resume_mode'), ('resume_versions', 'original'))"
                )
            )
            assert columns.all() == []
            assert await conn.scalar(text("select to_regtype('resume_mode')")) is None
    finally:
        await engine.dispose()
        await drop_database(scratch)


async def test_practice_upgrade_defaults_and_downgrade(settings: Settings) -> None:
    url = make_url(str(settings.database_url))
    scratch = url.set(database=f"{url.database}_migrations").render_as_string(hide_password=False)
    config = alembic_config(scratch)
    await recreate_database(scratch)
    engine = create_engine(scratch)
    try:
        await asyncio.to_thread(command.upgrade, config, "0025")
        async with engine.begin() as conn:
            company = await conn.scalar(
                text(
                    "insert into companies (name, normalized_name) values ('Acme', 'acme') "
                    "returning id"
                )
            )
            job = await conn.scalar(
                text(
                    "insert into jobs (company_id, title, apply_url, dedupe_key, role_key) "
                    "values (:company, 'Engineer', 'https://example.com/1', 'e', 'e') returning id"
                ),
                {"company": company},
            )
            await conn.execute(
                text("insert into applications (job_id, channel) values (:job, 'ats')"),
                {"job": job},
            )
        await asyncio.to_thread(command.upgrade, config, "0026")
        async with engine.connect() as conn:
            assert await conn.scalar(text("select practice from applications")) is False

        await asyncio.to_thread(command.downgrade, config, "0025")
        async with engine.connect() as conn:
            columns = await conn.scalars(
                text(
                    "select column_name from information_schema.columns "
                    "where table_name = 'applications' and column_name = 'practice'"
                )
            )
            assert columns.all() == []
    finally:
        await engine.dispose()
        await drop_database(scratch)


async def test_ratings_downgrade_keeps_hand_labels_unless_told_to_drop_them(
    settings: Settings,
) -> None:
    url = make_url(str(settings.database_url))
    scratch = url.set(database=f"{url.database}_migrations").render_as_string(hide_password=False)
    config = alembic_config(scratch)
    await recreate_database(scratch)
    engine = create_engine(scratch)
    try:
        await asyncio.to_thread(command.upgrade, config, "0029")
        async with engine.begin() as conn:
            company = await conn.scalar(
                text(
                    "insert into companies (name, normalized_name) values ('Acme', 'acme') "
                    "returning id"
                )
            )
            job = await conn.scalar(
                text(
                    "insert into jobs (company_id, title, apply_url, dedupe_key, role_key) "
                    "values (:company, 'Role', 'https://example.com/1', 'role', 'role') "
                    "returning id"
                ),
                {"company": company},
            )
            await conn.execute(
                text(
                    "insert into job_ratings (job_id, verdict, source, rated_at) "
                    "values (:job, 'yes', 'manual', now())"
                ),
                {"job": job},
            )

        with pytest.raises(RuntimeError, match="drop_job_ratings"):
            await asyncio.to_thread(command.downgrade, config, "0028")
        async with engine.connect() as conn:
            assert await conn.scalar(text("select count(*) from job_ratings")) == 1

        config.cmd_opts = argparse.Namespace(x=["drop_job_ratings=1"])
        await asyncio.to_thread(command.downgrade, config, "0028")
        async with engine.connect() as conn:
            assert await conn.scalar(text("select to_regclass('job_ratings')")) is None
    finally:
        await engine.dispose()
        await drop_database(scratch)


async def test_question_meanings_upgrade_defaults_and_downgrade(settings: Settings) -> None:
    url = make_url(str(settings.database_url))
    scratch = url.set(database=f"{url.database}_migrations").render_as_string(hide_password=False)
    config = alembic_config(scratch)
    await recreate_database(scratch)
    engine = create_engine(scratch)
    try:
        await asyncio.to_thread(command.upgrade, config, "0033")
        async with engine.connect() as conn:
            assert await conn.scalar(text("select to_regclass('question_meanings')")) is None

        await asyncio.to_thread(command.upgrade, config, "0034")
        async with engine.begin() as conn:
            await conn.execute(
                text(
                    "insert into question_meanings (wording, group_id, decided_by) "
                    "values ('are you open to relocating', gen_random_uuid(), 'human')"
                )
            )
        async with engine.connect() as conn:
            row = (
                await conn.execute(
                    text(
                        "select decided_by::text, model, prompt_version, "
                        "created_at is not null, updated_at is not null from question_meanings"
                    )
                )
            ).one()
            assert tuple(row) == ("human", None, None, True, True)
            labels = await conn.scalar(text("select enum_range(null::meaning_decider)::text[]"))
            assert labels == ["exact", "model", "human"]

        await asyncio.to_thread(command.downgrade, config, "0033")
        async with engine.connect() as conn:
            assert await conn.scalar(text("select to_regclass('question_meanings')")) is None
            assert await conn.scalar(text("select to_regtype('meaning_decider')")) is None

        await asyncio.to_thread(command.upgrade, config, "0034")
        async with engine.connect() as conn:
            assert await conn.scalar(text("select count(*) from question_meanings")) == 0
    finally:
        await engine.dispose()
        await drop_database(scratch)


async def test_captcha_status_upgrade_and_downgrade(settings: Settings) -> None:
    url = make_url(str(settings.database_url))
    scratch = url.set(database=f"{url.database}_migrations").render_as_string(hide_password=False)
    config = alembic_config(scratch)
    await recreate_database(scratch)
    engine = create_engine(scratch)
    try:
        await asyncio.to_thread(command.upgrade, config, "0035")
        async with engine.begin() as conn:
            labels = await conn.scalar(text("select enum_range(null::application_status)::text[]"))
            assert labels[labels.index("needs_human") + 1] == "captcha"
            company = await conn.scalar(
                text(
                    "insert into companies (name, normalized_name) values ('Acme', 'acme') "
                    "returning id"
                )
            )
            job = await conn.scalar(
                text(
                    "insert into jobs (company_id, title, apply_url, dedupe_key, role_key) "
                    "values (:company, 'Engineer', 'https://example.com/1', 'e', 'e') returning id"
                ),
                {"company": company},
            )
            await conn.execute(
                text(
                    "insert into applications (job_id, channel, status) "
                    "values (:job, 'ats', 'captcha')"
                ),
                {"job": job},
            )

        await asyncio.to_thread(command.downgrade, config, "0034")
        async with engine.connect() as conn:
            status = await conn.scalar(text("select status::text from applications"))
            assert status == "needs_human"
    finally:
        await engine.dispose()
        await drop_database(scratch)
