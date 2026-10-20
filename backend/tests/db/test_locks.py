import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncEngine

from teky.db.locks import Lock


def test_every_lock_has_its_own_key() -> None:
    # IntEnum turns a repeated value into a silent alias, so count the names.
    assert len(Lock.__members__) == len({lock.value for lock in Lock})


@pytest.mark.db
async def test_an_ingest_run_does_not_hold_up_a_submit(engine: AsyncEngine) -> None:
    async with engine.connect() as ingest, engine.connect() as submit:
        assert await ingest.scalar(select(func.pg_try_advisory_lock(Lock.INGEST_RUN)))
        try:
            async with submit.begin():
                assert await submit.scalar(
                    select(func.pg_try_advisory_xact_lock(Lock.APPLY_DAILY_CAP))
                )
                assert await submit.scalar(select(func.pg_try_advisory_xact_lock(Lock.SEND_CAP)))
        finally:
            await ingest.scalar(select(func.pg_advisory_unlock(Lock.INGEST_RUN)))
