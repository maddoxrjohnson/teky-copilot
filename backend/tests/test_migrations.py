import asyncio

import pytest
from alembic import command
from sqlalchemy import Enum, make_url, text
from sqlalchemy.ext.asyncio import AsyncEngine

from teky.config import Settings
from teky.db.base import Base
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
