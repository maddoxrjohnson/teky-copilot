import uuid

from teky.worker.queue import enqueue_tailor
from tests.fakes import FakeQueue


async def test_enqueue_tailor_dedupes_by_application() -> None:
    queue = FakeQueue()
    first, second = uuid.uuid4(), uuid.uuid4()
    assert await enqueue_tailor(queue, first)
    assert not await enqueue_tailor(queue, first)
    assert await enqueue_tailor(queue, second)
    assert queue.jobs == {
        f"tailor:{first}": ("tailor", (str(first),)),
        f"tailor:{second}": ("tailor", (str(second),)),
    }
