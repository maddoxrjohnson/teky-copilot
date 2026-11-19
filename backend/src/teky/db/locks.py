from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from enum import IntEnum

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker


class Lock(IntEnum):
    """Postgres advisory lock keys. Session and transaction locks share one key space, so every
    key Teky takes lives here, where a clash shows."""

    INGEST_RUN = 0x7E4B_0001
    APPLY_DAILY_CAP = 0x7E4B_0002
    SEND_CAP = 0x7E4B_0003
    POLL_BOARDS = 0x7E4B_0004
    POLL_ADZUNA = 0x7E4B_0005
    POLL_FEEDS = 0x7E4B_0006


@asynccontextmanager
async def advisory_lock(
    sessionmaker: async_sessionmaker[AsyncSession], key: Lock
) -> AsyncIterator[bool]:
    # A session-level lock lives on its connection, so it gets a connection of its own, held for
    # the whole run, in autocommit so that it never sits idle inside a transaction.
    engine: AsyncEngine = sessionmaker.kw["bind"]
    async with engine.connect() as conn:
        await conn.execution_options(isolation_level="AUTOCOMMIT")
        acquired = bool(await conn.scalar(select(func.pg_try_advisory_lock(key))))
        try:
            yield acquired
        finally:
            if acquired:
                await conn.scalar(select(func.pg_advisory_unlock(key)))
