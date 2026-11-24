import asyncio
import functools
import os
import re
import shutil
import sys
from collections.abc import AsyncIterator
from pathlib import Path

import httpx
import pytest
from alembic import command
from asgi_lifespan import LifespanManager
from sqlalchemy import make_url, text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from teky.api.app import create_app
from teky.api.deps import get_session, get_sessionmaker
from teky.config import REPO_ROOT, Settings
from teky.db.base import Base
from teky.db.session import create_engine, create_sessionmaker
from teky.http import create_http_client
from teky.llm.fake import FakeLLM
from tests.database import alembic_config, recreate_database
from tests.fakes import FakeQueue
from tests.lanes import TEST_LOCK, acquire_test_lock, database_name


@pytest.fixture(scope="session")
def settings(tmp_path_factory: pytest.TempPathFactory) -> Settings:
    base = Settings(env="test", _env_file=None)  # type: ignore[call-arg]
    url = make_url(str(base.database_url))
    # Each worktree lane and each xdist worker gets its own database.
    name = database_name(str(url.database), REPO_ROOT, os.environ.get("PYTEST_XDIST_WORKER"))
    test_url = url.set(database=name)
    # Copies of the examples, so no test reads or overwrites the real profile.yaml.
    files = tmp_path_factory.mktemp("files")
    profile = shutil.copy(REPO_ROOT / "profile.example.yaml", files / "profile.yaml")
    prefs = shutil.copy(REPO_ROOT / "preferences.example.yaml", files / "preferences.yaml")
    return base.model_copy(
        update={
            "profile_path": profile,
            "preferences_path": prefs,
            "database_url": test_url.render_as_string(hide_password=False),
            # The API only serves files from here, and every test's tmp_path is inside it.
            "artifacts_dir": tmp_path_factory.getbasetemp(),
            "sign_ins_dir": tmp_path_factory.mktemp("sign-ins"),
        }
    )


async def no_sleep(seconds: float) -> None:
    pass


@pytest.fixture
async def http(settings: Settings) -> AsyncIterator[httpx.AsyncClient]:
    fast = settings.model_copy(update={"http_requests_per_second": 1000.0, "http_burst": 100})
    async with create_http_client(fast, sleep=no_sleep) as client:
        yield client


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


@pytest.fixture(scope="session")
def artifacts_dir(pytestconfig: pytest.Config) -> Path:
    # Compiles are keyed by the tex they came from, so keeping them across runs is safe and saves
    # real tectonic tests most of their time.
    assert pytestconfig.cache is not None
    return pytestconfig.cache.mkdir("artifacts")


@pytest.fixture
def queue() -> FakeQueue:
    return FakeQueue()


@pytest.fixture
def llm() -> FakeLLM:
    return FakeLLM()


@pytest.fixture
def api_settings(settings: Settings) -> Settings:
    # Overridden by test modules that need the API configured differently.
    return settings


@pytest.fixture
async def client(
    api_settings: Settings, db: AsyncSession, queue: FakeQueue, llm: FakeLLM
) -> AsyncIterator[httpx.AsyncClient]:
    app = create_app(api_settings, queue=queue, llm=llm)

    # A savepoint per request, so a failing request undoes its own work and not the test's setup.
    # A request may commit partway (the copilot does, before a slow model call); that ends the
    # savepoint, and what follows autobegins its own, as a real session would.
    async def session_override() -> AsyncIterator[AsyncSession]:
        nested = await db.begin_nested()
        try:
            yield db
        except Exception:
            # After a commit partway, only what came after it is still this request's to undo.
            await (nested.rollback() if nested.is_active else db.rollback())
            raise
        if nested.is_active:
            await nested.commit()

    app.dependency_overrides[get_session] = session_override
    # Sessions of their own for routes that commit before a slow call, on the test's connection.
    app.dependency_overrides[get_sessionmaker] = lambda: async_sessionmaker(
        bind=db.bind, expire_on_commit=False, join_transaction_mode="create_savepoint"
    )
    async with (
        LifespanManager(app) as manager,
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=manager.app), base_url="http://localhost"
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


@pytest.fixture(autouse=True)
def public_dns(monkeypatch: pytest.MonkeyPatch) -> None:
    # Mocked hosts like boards.greenhouse.io must not hit real DNS before respx answers them.
    async def resolve(host: str, port: int) -> list[str]:
        return ["93.184.216.34"]

    monkeypatch.setattr("teky.http.resolve", resolve)


def pytest_configure(config: pytest.Config) -> None:
    config.stash[_shard] = shard_of(os.environ.get("TEKY_TEST_SHARD", ""))
    # One local test run at a time across all lanes (WSL memory). xdist workers run under their
    # controller's lock, and ci-local.sh takes it for its whole run.
    if os.environ.get("PYTEST_XDIST_WORKER") or os.environ.get("TEKY_TEST_LOCK_HELD"):
        return
    say = functools.partial(print, file=sys.stderr, flush=True)
    config.stash[_lock_fd] = acquire_test_lock(TEST_LOCK, say)


def pytest_unconfigure(config: pytest.Config) -> None:
    fd = config.stash.get(_lock_fd, None)
    if fd is not None:
        os.close(fd)


_lock_fd = pytest.StashKey[int]()
_shard = pytest.StashKey[tuple[int, int] | None]()


def shard_of(spec: str) -> tuple[int, int] | None:
    if not spec:
        return None
    m = re.fullmatch(r"(\d+)/(\d+)", spec)
    if not m or not 1 <= int(m[1]) <= int(m[2]):
        raise pytest.UsageError(f"TEKY_TEST_SHARD must be I/N with 1 <= I <= N, not {spec!r}")
    return int(m[1]), int(m[2])


# Last, so the shard splits what is left after -k/-m; every xdist worker collects in the same
# order, so they all keep the same items.
@pytest.hookimpl(trylast=True)
def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    skips: dict[str, pytest.MarkDecorator] = {}
    if not os.environ.get("TEKY_TEST_DB"):
        skips["db"] = pytest.mark.skip(reason="set TEKY_TEST_DB=1 with Postgres running")
    if not shutil.which(Settings(_env_file=None).tectonic_bin):  # type: ignore[call-arg]
        skips["tectonic"] = pytest.mark.skip(reason="tectonic is not installed")
    for item in items:
        for keyword, skip in skips.items():
            if keyword in item.keywords:
                item.add_marker(skip)
    shard = config.stash.get(_shard, None)
    if shard is None:
        return
    index, count = shard
    keep = [item for i, item in enumerate(items) if i % count == index - 1]
    drop = [item for i, item in enumerate(items) if i % count != index - 1]
    if drop:
        config.hook.pytest_deselected(items=drop)
        # Tells ci-local.sh that a shard with no tests left ran none because of the split, so
        # pytest's "no tests ran" isn't a failure there.
        marker = os.environ.get("TEKY_TEST_SHARD_DESELECTED")
        if marker:
            Path(marker).write_text("1")
    items[:] = keep
