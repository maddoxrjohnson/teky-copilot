from pathlib import Path

from alembic.config import Config
from sqlalchemy import make_url, text

from teky.db.session import create_engine

MIGRATIONS = Path(__file__).parents[1] / "migrations"


def alembic_config(database_url: str) -> Config:
    config = Config()
    config.set_main_option("script_location", str(MIGRATIONS))
    config.set_main_option("sqlalchemy.url", database_url)
    return config


async def _as_admin(database_url: str, *statements: str) -> None:
    url = make_url(database_url)
    admin = create_engine(url.set(database="postgres").render_as_string(hide_password=False))
    async with admin.execution_options(isolation_level="AUTOCOMMIT").connect() as conn:
        for statement in statements:
            await conn.execute(text(statement.format(name=url.database)))
    await admin.dispose()


async def recreate_database(database_url: str) -> None:
    await _as_admin(
        database_url, 'drop database if exists "{name}" with (force)', 'create database "{name}"'
    )


async def drop_database(database_url: str) -> None:
    await _as_admin(database_url, 'drop database if exists "{name}" with (force)')
