import uuid
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from teky.db.models import CopilotPairing
from teky.domain.applications import ApplicationStatus
from teky.domain.enums import ApplicationChannel
from teky.services.busy import busy_reason, mark_web_active, web_active_at
from tests.factories import make_application

NOW = datetime(2026, 11, 15, 12, 0, tzinfo=UTC)
APP = uuid.UUID("00000000-0000-0000-0000-000000000001")

pytestmark = pytest.mark.db


async def paired(db: AsyncSession, *, used_ago: timedelta | None, revoked: bool = False) -> None:
    db.add(
        CopilotPairing(
            id=uuid.uuid4(),
            token_hash=uuid.uuid4().hex,
            last_used_at=None if used_ago is None else NOW - used_ago,
            revoked_at=NOW - timedelta(hours=1) if revoked else None,
        )
    )
    await db.flush()


async def waiting_for_the_extension(db: AsyncSession) -> None:
    await make_application(
        db, status=ApplicationStatus.APPROVED, channel=ApplicationChannel.COPILOT
    )


async def test_idle(db: AsyncSession) -> None:
    assert await busy_reason(db, [], NOW) is None


@pytest.mark.parametrize(
    ("job_id", "reason"),
    [
        (f"prepare:{APP}", f"preparing application {APP}"),
        (f"submit:{APP}", f"submitting application {APP}"),
        (f"handoff:{APP}", f"application {APP} is open in a window for the user to finish"),
        (f"tailor:{APP}", f"tailoring the resume for application {APP}"),
        ("import_resume:abc123", "reading an uploaded resume"),
        (f"suggest:{APP}", f"suggesting outreach for application {APP}"),
        ("cron:send_outreach:1763208000000", "sending outreach emails"),
    ],
)
async def test_a_running_job_that_must_finish(db: AsyncSession, job_id: str, reason: str) -> None:
    assert await busy_reason(db, ["rescore:x", job_id], NOW) == reason


async def test_jobs_safe_to_cut_short_are_ignored(db: AsyncSession) -> None:
    ids = [f"rescore:{APP}", "cron:poll_boards:1763208000000", "ingest_now", f"contacts:{APP}"]
    assert await busy_reason(db, ids, NOW) is None


async def test_an_application_being_submitted(db: AsyncSession) -> None:
    app = await make_application(db, status=ApplicationStatus.SUBMITTING)
    assert await busy_reason(db, [], NOW) == f"submitting application {app.id}"


async def test_the_extension_filling_an_application(db: AsyncSession) -> None:
    await waiting_for_the_extension(db)
    await paired(db, used_ago=timedelta(minutes=3))
    assert await busy_reason(db, [], NOW) == "the extension is filling an application"


async def test_a_stale_pairing_isnt_filling(db: AsyncSession) -> None:
    await waiting_for_the_extension(db)
    await paired(db, used_ago=timedelta(minutes=11))
    await paired(db, used_ago=None)
    assert await busy_reason(db, [], NOW) is None


async def test_a_revoked_pairing_isnt_filling(db: AsyncSession) -> None:
    await waiting_for_the_extension(db)
    await paired(db, used_ago=timedelta(minutes=1), revoked=True)
    assert await busy_reason(db, [], NOW) is None


async def test_a_used_extension_with_nothing_to_fill(db: AsyncSession) -> None:
    await make_application(db, status=ApplicationStatus.APPROVED)
    await paired(db, used_ago=timedelta(minutes=1))
    assert await busy_reason(db, [], NOW) is None


class FakeRedis:
    def __init__(self) -> None:
        self.values: dict[str, str] = {}

    async def set(self, key: str, value: str, ex: timedelta | None = None) -> None:
        self.values[key] = value

    async def get(self, key: str) -> bytes | None:
        value = self.values.get(key)
        return None if value is None else value.encode()


@pytest.mark.parametrize(
    ("ago", "reason"),
    [
        (timedelta(minutes=14), "the dashboard was used in the last 15 minutes"),
        (timedelta(minutes=16), None),
    ],
)
async def test_recent_dashboard_use(db: AsyncSession, ago: timedelta, reason: str | None) -> None:
    redis = FakeRedis()
    await mark_web_active(redis, NOW - ago)
    assert await busy_reason(db, [], NOW, await web_active_at(redis)) == reason


async def test_a_running_job_comes_before_dashboard_use(db: AsyncSession) -> None:
    reason = await busy_reason(db, [f"prepare:{APP}"], NOW, NOW)
    assert reason == f"preparing application {APP}"


async def test_never_used_dashboard_reads_as_none() -> None:
    assert await web_active_at(FakeRedis()) is None
