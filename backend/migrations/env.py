import asyncio
from logging.config import fileConfig

from alembic import context
from sqlalchemy.engine import Connection

from teky.config import get_settings
from teky.db import models  # noqa: F401  registers tables on Base.metadata
from teky.db.base import Base
from teky.db.session import create_engine

config = context.config
if config.config_file_name:
    fileConfig(config.config_file_name)

target_metadata = Base.metadata


def url() -> str:
    return config.get_main_option("sqlalchemy.url") or str(get_settings().database_url)


def run_offline() -> None:
    context.configure(url=url(), target_metadata=target_metadata, literal_binds=True)
    with context.begin_transaction():
        context.run_migrations()


def do_run(connection: Connection) -> None:
    context.configure(
        connection=connection,
        target_metadata=target_metadata,
        compare_type=True,
        compare_server_default=True,
    )
    with context.begin_transaction():
        context.run_migrations()


async def run_online() -> None:
    engine = create_engine(url())
    async with engine.connect() as connection:
        await connection.run_sync(do_run)
    await engine.dispose()


if context.is_offline_mode():
    run_offline()
else:
    asyncio.run(run_online())
