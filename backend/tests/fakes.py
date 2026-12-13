import uuid
from datetime import datetime
from typing import Any

from teky.network.brave import BraveBudget


class FakeQueue:
    def __init__(self) -> None:
        self.jobs: dict[str, tuple[str, tuple[Any, ...]]] = {}

    async def enqueue_job(
        self, function: str, *args: Any, _job_id: str | None = None
    ) -> object | None:
        job_id = _job_id or uuid.uuid4().hex
        if job_id in self.jobs:
            return None
        self.jobs[job_id] = (function, args)
        return job_id


async def no_pause() -> None:
    """An adapter pace that doesn't wait, for tests."""


class FakeRedis:
    """The few Redis calls a Brave budget makes."""

    def __init__(self) -> None:
        self.values: dict[str, int] = {}
        self.expires: dict[str, int] = {}

    async def incr(self, key: str) -> int:
        self.values[key] = self.values.get(key, 0) + 1
        return self.values[key]

    async def expire(self, key: str, seconds: int) -> None:
        self.expires[key] = seconds

    async def get(self, key: str) -> bytes | None:
        value = self.values.get(key)
        return None if value is None else str(value).encode()

    async def set(self, key: str, value: int, ex: int | None = None) -> None:
        self.values[key] = value
        if ex is not None:
            self.expires[key] = ex


def a_budget(
    per_day: int = 1000,
    per_week: int = 1000,
    *,
    redis: FakeRedis | None = None,
    now: datetime | None = None,
) -> BraveBudget:
    if now is None:
        return BraveBudget(redis or FakeRedis(), per_day=per_day, per_week=per_week)
    return BraveBudget(redis or FakeRedis(), per_day=per_day, per_week=per_week, now=lambda: now)


class FakeArq(FakeQueue, FakeRedis):
    """What a worker context's redis does: queues jobs and keeps counters."""

    def __init__(self) -> None:
        FakeQueue.__init__(self)
        FakeRedis.__init__(self)
