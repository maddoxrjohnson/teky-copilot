import asyncio
import re
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
import yaml
from arq import Retry
from pydantic import SecretStr
from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from teky.apply.adapters.oracle import ORACLE_CODE
from teky.config import REPO_ROOT, Settings, get_settings
from teky.db.models import Application, Job
from teky.domain.applications import ApplicationStatus
from teky.domain.enums import ApplicationChannel
from teky.services import applying, security_codes
from teky.worker import applications as application_jobs
from teky.worker import main
from tests.factories import make_application
from tests.fakes import FakeQueue
from tests.resume.samples import small_master, write_master


def registered() -> dict[str | None, Any]:
    return {getattr(f, "name", None): f for f in main.WorkerSettings.functions}


def test_apply_tasks_outlast_their_deadline_and_submit_runs_once() -> None:
    functions = registered()
    deadline = get_settings().apply_deadline
    assert functions["prepare_application"].timeout_s > deadline + applying.MAIL_WAIT_S
    assert functions["submit_application"].timeout_s > deadline + applying.MAIL_WAIT_S
    assert functions["submit_application"].max_tries == 1


def test_a_deploy_waits_out_the_longest_application_run() -> None:
    compose = yaml.safe_load((REPO_ROOT / "compose.prod.yaml").read_text())
    grace = compose["services"]["worker"]["stop_grace_period"]
    number, unit = re.fullmatch(r"(\d+)([sm])", grace).groups()  # type: ignore[union-attr]
    seconds = int(number) * (60 if unit == "m" else 1)
    # Docker's SIGKILL must not land while a prepare still waits for its emailed code.
    assert seconds >= main.WorkerSettings.job_completion_wait + 30


def test_notifications_go_out_every_minute_and_the_digest_hourly() -> None:
    crons = {job.name: job for job in main.WorkerSettings.cron_jobs}
    assert crons["cron:dispatch_notifications"].minute is None
    assert crons["cron:daily_digest"].minute == 0
    assert crons["cron:sweep_applications"].minute == set(range(0, 60, 10))


async def test_submit_does_nothing_without_preferences(settings: Settings) -> None:
    ctx = {"settings": settings.model_copy(update={"preferences_path": REPO_ROOT / "nope.yaml"})}
    assert await application_jobs.submit_application(
        ctx, "00000000-0000-0000-0000-000000000000"
    ) == ("not_configured")


@pytest.mark.db
async def test_the_sweep_queues_lost_work_and_hands_stuck_submits_to_a_person(
    db: AsyncSession, settings: Settings, tmp_path: Path
) -> None:
    stale = await make_application(db, status=ApplicationStatus.TAILORED)
    fresh = await make_application(db, status=ApplicationStatus.TAILORED)
    copilot = await make_application(
        db, status=ApplicationStatus.APPROVED, channel=ApplicationChannel.COPILOT
    )
    approved = await make_application(db, status=ApplicationStatus.APPROVED)
    stuck = await make_application(db, status=ApplicationStatus.SUBMITTING)
    await db.execute(
        update(Application)
        .where(Application.id.in_([stale.id, stuck.id]))
        .values(updated_at=datetime.now(UTC) - timedelta(hours=1))
    )
    queue = FakeQueue()
    ctx = {
        "settings": settings.model_copy(
            update={
                "preferences_path": REPO_ROOT / "preferences.example.yaml",
                "resume_path": write_master(tmp_path / "master.yaml", small_master()),
            }
        ),
        "redis": queue,
        "sessionmaker": async_sessionmaker(
            bind=db.bind, expire_on_commit=False, join_transaction_mode="create_savepoint"
        ),
    }

    assert await application_jobs.sweep_applications(ctx) == {
        "prepare": 1,
        "submit": 1,
        "suggest": 2,
        "recovered": 1,
    }
    await db.refresh(stuck)
    assert stuck.status is ApplicationStatus.NEEDS_HUMAN
    assert set(queue.jobs) == {
        f"prepare:{stale.id}",
        f"submit:{approved.id}",
        f"suggest:{copilot.id}",
        f"suggest:{approved.id}",
    }
    assert f"prepare:{fresh.id}" not in queue.jobs
    assert f"submit:{copilot.id}" not in queue.jobs


@pytest.mark.db
async def test_a_skipped_submit_never_starts_a_browser(
    db: AsyncSession, settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    launched: list[Settings] = []

    def open_browser(settings: Settings, **_: Any) -> Any:
        launched.append(settings)
        raise AssertionError("no browser for a submit with nothing to do")

    monkeypatch.setattr(application_jobs, "open_browser", open_browser)
    app = await make_application(db, status=ApplicationStatus.TAILORED)
    ctx = {
        "settings": settings.model_copy(
            update={"preferences_path": REPO_ROOT / "preferences.example.yaml"}
        ),
        "sessionmaker": async_sessionmaker(
            bind=db.bind, expire_on_commit=False, join_transaction_mode="create_savepoint"
        ),
    }

    assert await application_jobs.submit_application(ctx, str(app.id)) == "skipped"
    assert launched == []


@pytest.mark.parametrize("windows_chrome", [True, False])
async def test_a_hand_off_window_is_sized_by_the_users_screen(
    settings: Settings, monkeypatch: pytest.MonkeyPatch, windows_chrome: bool
) -> None:
    # Their own Windows Chrome or a WSLg window, it's on their screen either way, so it never
    # gets the fixed viewport hidden runs use.
    sessions: list[dict[str, Any]] = []

    @asynccontextmanager
    async def browser(*_: Any, **__: Any) -> AsyncIterator[str]:
        yield "browser"

    @asynccontextmanager
    async def session(browser: str, *_: Any, **kwargs: Any) -> AsyncIterator[SimpleNamespace]:
        sessions.append(kwargs)
        yield SimpleNamespace(page=None)

    async def hand_off(_: Any, application_id: uuid.UUID, **kwargs: Any) -> Any:
        async with kwargs["open_window"](application_id):
            return applying.HandoffOutcome.CLOSED

    async def nothing(_: Any) -> None:
        return None

    monkeypatch.setattr(application_jobs.windows_chrome, "available", lambda: windows_chrome)
    monkeypatch.setattr(application_jobs.windows_chrome, "windows_chrome", browser)
    monkeypatch.setattr(application_jobs, "async_playwright", browser)
    monkeypatch.setattr(application_jobs, "open_browser", browser)
    monkeypatch.setattr(application_jobs.windows_chrome, "has_display", lambda: True)
    monkeypatch.setattr(application_jobs, "application_session", session)
    monkeypatch.setattr(application_jobs, "hide_window", nothing)
    monkeypatch.setattr(application_jobs.applying, "hand_off", hand_off)

    async def not_oracle(*_: Any) -> bool:
        return False

    monkeypatch.setattr(application_jobs, "_goes_to_oracle", not_oracle)
    ctx = {"settings": settings, "sessionmaker": None}

    assert await application_jobs.handoff_application(ctx, str(uuid.uuid4())) == "closed"
    assert sessions == [{"trace": False, "shown": True}]


def account_store(ctx: dict[str, Any]) -> Any:
    return application_jobs._adapters(ctx).keywords["accounts"]


def test_workday_accounts_are_made_with_the_profile_email(settings: Settings) -> None:
    keyed = settings.model_copy(update={"secret_key": SecretStr("a long enough test key")})

    store = account_store({"settings": keyed, "sessionmaker": None})

    assert store.email == "jordan.rivera@example.com"


def test_a_set_ats_account_email_replaces_the_profile_email_even_without_a_profile(
    settings: Settings, tmp_path: Path
) -> None:
    keyed = settings.model_copy(
        update={
            "secret_key": SecretStr("a long enough test key"),
            "ats_account_email": "pat@example.com",
            "profile_path": tmp_path / "missing.yaml",
        }
    )

    store = account_store({"settings": keyed, "sessionmaker": None})

    assert store.email == "pat@example.com"


def test_taleo_accounts_are_off_unless_turned_on(settings: Settings) -> None:
    keyed = settings.model_copy(update={"secret_key": SecretStr("a long enough test key")})

    adapters = application_jobs._adapters({"settings": keyed, "sessionmaker": None})
    assert adapters.keywords["taleo_accounts"] is None

    on = keyed.model_copy(update={"taleo_accounts": True})
    adapters = application_jobs._adapters({"settings": on, "sessionmaker": None})
    assert adapters.keywords["taleo_accounts"] is adapters.keywords["accounts"]
    assert adapters.keywords["taleo_accounts"] is not None


def test_oracle_gets_the_profile_email_and_ticks_terms_only_when_settings_allow(
    settings: Settings, tmp_path: Path
) -> None:
    keyed = settings.model_copy(update={"secret_key": SecretStr("a long enough test key")})

    adapters = application_jobs._adapters({"settings": keyed, "sessionmaker": None})

    assert adapters.keywords["email"] == "jordan.rivera@example.com"
    assert adapters.keywords["tick_terms_boxes"] is False

    prefs = tmp_path / "preferences.yaml"
    prefs.write_text(keyed.preferences_path.read_text() + "\ntick_terms_boxes: true\n")
    ticking = keyed.model_copy(update={"preferences_path": prefs})
    adapters = application_jobs._adapters({"settings": ticking, "sessionmaker": None})
    assert adapters.keywords["tick_terms_boxes"] is True


@pytest.fixture
def fake_prepare(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """The prepare job with its browser and service stubbed; the list holds ids prepared."""
    prepared: list[str] = []

    @asynccontextmanager
    async def browsing(settings: Settings, kind: str) -> AsyncIterator[Any]:
        yield None

    async def prepare(sessionmaker: Any, app_id: uuid.UUID, **_: Any) -> Any:
        prepared.append(str(app_id))
        return SimpleNamespace(id=app_id)

    monkeypatch.setattr(application_jobs, "master_resume", lambda *_: object())
    monkeypatch.setattr(application_jobs, "_browsing", browsing)
    monkeypatch.setattr(application_jobs, "_adapters", lambda _: None)
    monkeypatch.setattr(application_jobs, "_verify_source", lambda *_, **__: None)
    monkeypatch.setattr(application_jobs.applying, "prepare_application", prepare)
    monkeypatch.setattr(application_jobs, "_preparing", set())

    async def not_oracle(*_: Any) -> bool:
        return False

    monkeypatch.setattr(application_jobs, "_goes_to_oracle", not_oracle)
    return prepared


def prepare_ctx(settings: Settings, job_try: int = 1) -> dict[str, Any]:
    return {
        "settings": settings.model_copy(update={"prepare_slots": 2}),
        "sessionmaker": None,
        "llm": None,
        "job_try": job_try,
    }


async def test_a_prepare_with_every_slot_taken_comes_back_later(
    settings: Settings, fake_prepare: list[str]
) -> None:
    application_jobs._preparing.update({"a", "b"})

    with pytest.raises(Retry) as raised:
        await application_jobs.prepare_application(prepare_ctx(settings), str(uuid.uuid4()))

    assert 60_000 <= (raised.value.defer_score or 0) <= 120_000
    assert fake_prepare == []
    assert application_jobs._preparing == {"a", "b"}


async def test_a_prepare_on_its_last_try_runs_even_with_every_slot_taken(
    settings: Settings, fake_prepare: list[str]
) -> None:
    application_jobs._preparing.update({"a", "b"})
    app_id = str(uuid.uuid4())
    last = registered()["prepare_application"].max_tries

    assert await application_jobs.prepare_application(prepare_ctx(settings, last), app_id) == app_id
    assert fake_prepare == [app_id]

    with pytest.raises(Retry):
        await application_jobs.prepare_application(prepare_ctx(settings, last - 1), app_id)


async def test_a_prepare_with_a_free_slot_runs_and_frees_it(
    settings: Settings, fake_prepare: list[str]
) -> None:
    application_jobs._preparing.add("a")
    app_id = str(uuid.uuid4())

    assert await application_jobs.prepare_application(prepare_ctx(settings), app_id) == app_id
    assert fake_prepare == [app_id]
    assert application_jobs._preparing == {"a"}


@pytest.mark.parametrize("error", [RuntimeError("page died"), asyncio.CancelledError()])
async def test_a_prepare_frees_its_slot_when_it_fails_or_is_cancelled(
    settings: Settings,
    fake_prepare: list[str],
    monkeypatch: pytest.MonkeyPatch,
    error: BaseException,
) -> None:
    held: list[set[str]] = []

    async def prepare(sessionmaker: Any, app_id: uuid.UUID, **_: Any) -> Any:
        held.append(set(application_jobs._preparing))
        raise error

    monkeypatch.setattr(application_jobs.applying, "prepare_application", prepare)
    app_id = str(uuid.uuid4())

    with pytest.raises(type(error)):
        await application_jobs.prepare_application(prepare_ctx(settings), app_id)
    assert held == [{app_id}]
    assert application_jobs._preparing == set()


def test_a_days_batch_of_prepares_never_runs_out_of_tries() -> None:
    # Ten queued together with two slots: unluckily, one waits for the other nine, five rounds of
    # the longest prepare plus a freed slot sitting idle until a deferred job's timer (up to
    # 120 s) fires, deferred by at least a minute each time.
    rounds = -(-9 // 2)
    tries_needed = rounds * (main._APPLY_TIMEOUT + 120) // 60 + 1
    assert registered()["prepare_application"].max_tries > tries_needed
    # Oracle's go one at a time, so the last of ten Oracle ones waits nine rounds.
    oracle_tries_needed = 9 * (main._APPLY_TIMEOUT + 120) // 60 + 1
    assert registered()["prepare_application"].max_tries > oracle_tries_needed


class FakeRedis:
    """What the worker asks of Redis for code retries and Oracle's code turn."""

    def __init__(self) -> None:
        self.keys: dict[str, Any] = {}
        self.ttls: dict[str, timedelta | None] = {}
        self.hashes: dict[str, dict[str, str]] = {}
        self.jobs: list[tuple[str, tuple[Any, ...], str | None, timedelta | None]] = []

    async def set(
        self,
        key: str,
        value: str,
        *,
        ex: timedelta | None = None,
        px: int | None = None,
        nx: bool = False,
    ) -> bool | None:
        if nx and key in self.keys:
            return None
        self.keys[key] = value
        self.ttls[key] = ex
        return True

    async def get(self, key: str) -> Any:
        return self.keys.get(key)

    async def delete(self, key: str) -> None:
        self.keys.pop(key, None)

    async def exists(self, *keys: str) -> int:
        return sum(key in self.keys for key in keys)

    async def hset(self, name: str, key: str, value: str) -> None:
        self.hashes.setdefault(name, {})[key] = value

    async def hdel(self, name: str, key: str) -> None:
        self.hashes.get(name, {}).pop(key, None)

    async def hgetall(self, name: str) -> dict[str, str]:
        return dict(self.hashes.get(name, {}))

    async def enqueue_job(
        self,
        function: str,
        *args: Any,
        _job_id: str | None = None,
        _defer_by: timedelta | None = None,
    ) -> object:
        self.jobs.append((function, args, _job_id, _defer_by))
        return object()


ORACLE = "acme.fa.us2.oraclecloud.com"
ORACLE_JOB = f"https://{ORACLE}/hcmUI/CandidateExperience/en/sites/CX/job/123"
# Before fake_prepare stubs it out.
VERIFY_SOURCE = application_jobs._verify_source
GOES_TO_ORACLE = application_jobs._goes_to_oracle
MISSED = security_codes.OracleCode(None)
AMBIGUOUS = security_codes.OracleCode(None, ambiguous=True)
FOUND = security_codes.OracleCode("482913")
CODE_PAGE = f"{ORACLE_CODE} candidate@example.com; finish this one in your own browser"


@dataclass
class OracleRun:
    """What the stubbed prepare does: each Oracle code wait finds the next of `waits`, then the
    application stops with `reason` (or goes to review without one)."""

    redis: FakeRedis
    ctx: dict[str, Any]
    waits: list[security_codes.OracleCode] = field(default_factory=list)
    reason: str | None = CODE_PAGE
    prepared: list[str] = field(default_factory=list)
    # Whether the Oracle gate was held as each prepare ran.
    gate_held: list[bool] = field(default_factory=list)
    hold: asyncio.Event = field(default_factory=asyncio.Event)
    entered: asyncio.Event = field(default_factory=asyncio.Event)
    error: Exception | None = None


@pytest.fixture
def oracle_run(
    db: AsyncSession,
    settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
    fake_prepare: list[str],
) -> OracleRun:
    sessionmaker = async_sessionmaker(
        bind=db.bind, expire_on_commit=False, join_transaction_mode="create_savepoint"
    )
    redis = FakeRedis()
    run = OracleRun(redis, prepare_ctx(settings) | {"redis": redis, "sessionmaker": sessionmaker})
    run.hold.set()

    async def read_mail(ctx: dict[str, Any], event: str, work: Any) -> Any:
        return await work(None)

    async def wait(*_: Any, **__: Any) -> security_codes.OracleCode:
        return run.waits.pop(0)

    async def prepare(maker: Any, app_id: uuid.UUID, **kwargs: Any) -> Any:
        run.prepared.append(str(app_id))
        run.entered.set()
        run.gate_held.append(await redis.get("teky:oracle-gate") is not None)
        async with asyncio.timeout(5):
            await run.hold.wait()
        if run.error is not None:
            raise run.error
        while run.waits:
            await kwargs["verify_source"](ORACLE, datetime.now(UTC))
        status = ApplicationStatus.NEEDS_HUMAN if run.reason else ApplicationStatus.PENDING_REVIEW
        async with maker() as session, session.begin():
            await session.execute(
                update(Application)
                .where(Application.id == app_id)
                .values(status=status, failure_reason=run.reason)
            )

    monkeypatch.setattr(application_jobs, "_verify_source", VERIFY_SOURCE)
    monkeypatch.setattr(application_jobs, "_goes_to_oracle", GOES_TO_ORACLE)
    monkeypatch.setattr(application_jobs, "_read_mail", read_mail)
    monkeypatch.setattr(security_codes, "wait_for_oracle_code", wait)
    monkeypatch.setattr(application_jobs.applying, "prepare_application", prepare)
    return run


async def started(run: OracleRun, running: asyncio.Task[Any]) -> None:
    entered = asyncio.ensure_future(run.entered.wait())
    await asyncio.wait([entered, running], timeout=5, return_when=asyncio.FIRST_COMPLETED)
    entered.cancel()
    if running.done():
        running.result()
    assert run.entered.is_set()


async def oracle_app(db: AsyncSession) -> Application:
    app = await make_application(db, status=ApplicationStatus.TAILORED)
    await db.execute(update(Job).where(Job.id == app.job_id).values(apply_url=ORACLE_JOB))
    return app


async def stopped_on_code(db: AsyncSession, run: OracleRun) -> str:
    app = await oracle_app(db)
    run.waits.append(MISSED)
    await application_jobs.prepare_application(run.ctx, str(app.id))
    return str(app.id)


@pytest.mark.db
async def test_a_code_that_never_came_queues_one_prepare_ten_minutes_later(
    db: AsyncSession, oracle_run: OracleRun
) -> None:
    app_id = await stopped_on_code(db, oracle_run)

    [(function, args, job_id, defer)] = oracle_run.redis.jobs
    assert (function, args[0], job_id, defer) == (
        "prepare_application",
        app_id,
        f"prepare-code-retry:{app_id}",
        timedelta(minutes=10),
    )
    assert oracle_run.redis.ttls[f"teky:code-retry:{app_id}"] == timedelta(days=1)


@pytest.mark.db
@pytest.mark.parametrize(
    ("waits", "reason"),
    [
        ([AMBIGUOUS], CODE_PAGE),
        ([], "The employer's Oracle site refused Teky's automated sign-in at the email page"),
        ([FOUND], None),
        ([MISSED, FOUND], None),
        ([MISSED], "Oracle's form still has required fields empty"),
    ],
    ids=["ambiguous", "refused", "found", "found-on-a-later-wait", "stopped-elsewhere"],
)
async def test_no_prepare_is_queued_unless_it_stopped_on_a_code_that_never_came(
    db: AsyncSession,
    oracle_run: OracleRun,
    waits: list[security_codes.OracleCode],
    reason: str | None,
) -> None:
    app = await oracle_app(db)
    oracle_run.waits.extend(waits)
    oracle_run.reason = reason

    await application_jobs.prepare_application(oracle_run.ctx, str(app.id))

    assert oracle_run.redis.jobs == []


@pytest.mark.db
async def test_a_code_missed_again_the_same_day_queues_nothing_more(
    db: AsyncSession, oracle_run: OracleRun
) -> None:
    app_id = await stopped_on_code(db, oracle_run)
    oracle_run.waits.append(MISSED)
    await application_jobs.prepare_application(oracle_run.ctx, app_id)

    assert len(oracle_run.redis.jobs) == 1


@pytest.mark.db
async def test_the_retry_runs_when_nothing_happened_since(
    db: AsyncSession, oracle_run: OracleRun
) -> None:
    app_id = await stopped_on_code(db, oracle_run)
    [(_, args, _, _)] = oracle_run.redis.jobs

    await application_jobs.prepare_application(oracle_run.ctx, *args)

    assert oracle_run.prepared == [app_id, app_id]


@pytest.mark.db
@pytest.mark.parametrize(
    "since",
    ["prepared-again", "handed-off", "handoff-queued", "prepare-queued", "prepare-running"],
)
async def test_the_retry_does_nothing_once_something_happened(
    db: AsyncSession, oracle_run: OracleRun, since: str
) -> None:
    app_id = await stopped_on_code(db, oracle_run)
    [(_, args, _, _)] = oracle_run.redis.jobs
    changes: dict[str, Any] = {
        "prepared-again": {"status": ApplicationStatus.PENDING_REVIEW, "failure_reason": None},
        "handed-off": {"handed_off_at": datetime.now(UTC)},
    }
    if since in changes:
        await db.execute(
            update(Application).where(Application.id == uuid.UUID(app_id)).values(**changes[since])
        )
    elif since == "handoff-queued":
        oracle_run.redis.keys[f"arq:job:handoff:{app_id}"] = b"job"
    elif since == "prepare-queued":
        oracle_run.redis.keys[f"arq:job:prepare:{app_id}"] = b"job"
    else:
        oracle_run.redis.keys[f"arq:in-progress:prepare:{app_id}"] = b"1"

    await application_jobs.prepare_application(oracle_run.ctx, *args)

    assert oracle_run.prepared == [app_id]


@pytest.mark.db
async def test_one_oracle_application_goes_through_at_a_time(
    db: AsyncSession, oracle_run: OracleRun
) -> None:
    first, second = await oracle_app(db), await oracle_app(db)
    oracle_run.reason = None
    oracle_run.hold.clear()

    running = asyncio.create_task(
        application_jobs.prepare_application(oracle_run.ctx, str(first.id))
    )
    await started(oracle_run, running)
    with pytest.raises(Retry):
        await application_jobs.prepare_application(oracle_run.ctx, str(second.id))
    oracle_run.hold.set()
    await running
    await application_jobs.prepare_application(oracle_run.ctx, str(second.id))

    assert oracle_run.prepared == [str(first.id), str(second.id)]
    assert oracle_run.gate_held == [True, True]
    assert "teky:oracle-gate" not in oracle_run.redis.keys


@pytest.mark.db
async def test_a_last_try_without_the_oracle_gate_never_reads_oracles_code(
    db: AsyncSession, oracle_run: OracleRun, monkeypatch: pytest.MonkeyPatch
) -> None:
    app = await oracle_app(db)
    oracle_run.redis.keys["teky:oracle-gate"] = b"another job"
    oracle_run.waits = [security_codes.OracleCode("123456")]
    codes: list[str | None] = []

    async def prepare(maker: Any, app_id: uuid.UUID, **kwargs: Any) -> Any:
        codes.append(await kwargs["verify_source"](ORACLE, datetime.now(UTC), company="Acme"))

    monkeypatch.setattr(application_jobs.applying, "prepare_application", prepare)
    ctx = oracle_run.ctx | {"job_try": application_jobs.PREPARE_MAX_TRIES}

    await application_jobs.prepare_application(ctx, str(app.id))

    assert codes == [None]
    assert len(oracle_run.waits) == 1
    assert oracle_run.redis.keys["teky:oracle-gate"] == b"another job"


@pytest.mark.db
async def test_the_oracle_gate_is_let_go_when_a_prepare_fails(
    db: AsyncSession, oracle_run: OracleRun
) -> None:
    app = await oracle_app(db)
    oracle_run.error = RuntimeError("page died")

    with pytest.raises(RuntimeError):
        await application_jobs.prepare_application(oracle_run.ctx, str(app.id))

    assert "teky:oracle-gate" not in oracle_run.redis.keys


@pytest.mark.db
async def test_other_sites_never_wait_for_the_oracle_gate(
    db: AsyncSession, oracle_run: OracleRun
) -> None:
    app = await make_application(db, status=ApplicationStatus.TAILORED)
    oracle_run.redis.keys["teky:oracle-gate"] = b"another job"
    oracle_run.reason = None

    await application_jobs.prepare_application(oracle_run.ctx, str(app.id))

    assert oracle_run.prepared == [str(app.id)]
    assert oracle_run.gate_held == [True]
    assert oracle_run.redis.keys["teky:oracle-gate"] == b"another job"


@pytest.mark.db
async def test_a_stale_holder_never_lets_go_of_a_newer_jobs_gate(
    db: AsyncSession, oracle_run: OracleRun
) -> None:
    app = await oracle_app(db)
    oracle_run.reason = None
    oracle_run.hold.clear()
    running = asyncio.create_task(application_jobs.prepare_application(oracle_run.ctx, str(app.id)))
    await started(oracle_run, running)
    # Its hold ran out and another job took the gate.
    oracle_run.redis.keys["teky:oracle-gate"] = b"newer"
    oracle_run.hold.set()
    await running

    assert oracle_run.redis.keys["teky:oracle-gate"] == b"newer"


@pytest.mark.db
async def test_a_submit_leaves_an_oracle_application_approved_while_the_gate_is_held(
    db: AsyncSession, oracle_run: OracleRun, settings: Settings
) -> None:
    app = await oracle_app(db)
    oracle_run.redis.keys["teky:oracle-gate"] = b"another job"
    ctx = oracle_run.ctx | {
        "settings": settings.model_copy(
            update={"preferences_path": REPO_ROOT / "preferences.example.yaml"}
        )
    }

    assert await application_jobs.submit_application(ctx, str(app.id)) == "oracle_busy"


async def test_a_second_prepare_of_the_same_application_waits_for_the_first(
    settings: Settings, fake_prepare: list[str]
) -> None:
    app_id = str(uuid.uuid4())
    application_jobs._preparing.add(app_id)

    with pytest.raises(Retry):
        await application_jobs.prepare_application(prepare_ctx(settings), app_id)
    assert fake_prepare == []
