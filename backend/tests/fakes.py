import uuid
from typing import Any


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
