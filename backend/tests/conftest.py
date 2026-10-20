import asyncio
import os
from collections.abc import AsyncIterator

import httpx
import pytest
from alembic import command
from asgi_lifespan import LifespanManager
from sqlalchemy import make_url, text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from teky.api.app import create_app
from teky.api.deps import get_session
from teky.config import Settings
from teky.db.base import Base
from teky.db.session import create_engine, create_sessionmaker
from tests.database import alembic_config, recreate_database


@pytest.fixture(scope="session")
def settings() -> Settings:
    base = Settings(env="test", _env_file=None)  # type: ignore[call-arg]
    url = make_url(str(base.database_url))
    test_url = url.set(database=f"{url.database}_test")
    return base.model_copy(update={"database_url": test_url.render_as_string(hide_password=False)})


@pytest.fixture(scope="session")
async def engine(settings: Settings) -> AsyncIterator[AsyncEngine]:
    await recreate_database(str(settings.database_url))
    # env.py drives its own event loop, so it can't run on the test loop's thread.
    await asyncio.to_thread(command.upgrade, alembic_config(str(settings.database_url)), "head")

    engine = create_engine(str(settings.database_url))
    yield engine
    await engine.dispose()


@pytest.fixture
async def db(engine: AsyncEngine) -> AsyncIterator[AsyncSession]:
    async with engine.connect() as conn:
        outer = await conn.begin()
        session = AsyncSession(
            bind=conn, expire_on_commit=False, join_transaction_mode="create_savepoint"
        )
        try:
            yield session
        finally:
            await session.close()
            await outer.rollback()


@pytest.fixture
async def client(settings: Settings, db: AsyncSession) -> AsyncIterator[httpx.AsyncClient]:
    app = create_app(settings)

    # A savepoint per request, so a failing request undoes its own work and not the test's setup.
    async def session_override() -> AsyncIterator[AsyncSession]:
        async with db.begin_nested():
            yield db

    app.dependency_overrides[get_session] = session_override
    async with (
        LifespanManager(app) as manager,
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=manager.app), base_url="http://test"
        ) as client,
    ):
        yield client


@pytest.fixture
async def committed(engine: AsyncEngine) -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    # For tests that need more than one connection, so they can't share the rolled-back one.
    yield create_sessionmaker(engine)
    tables = ", ".join(table.name for table in Base.metadata.sorted_tables)
    async with engine.begin() as conn:
        await conn.execute(text(f"truncate {tables} cascade"))


def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    if os.environ.get("TEKY_TEST_DB"):
        return
    skip = pytest.mark.skip(reason="set TEKY_TEST_DB=1 with Postgres running")
    for item in items:
        if "db" in item.keywords:
            item.add_marker(skip)
