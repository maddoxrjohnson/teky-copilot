import uuid

from teky.worker.queue import enqueue_discover_contacts, enqueue_suggest_outreach, enqueue_tailor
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


async def test_enqueue_discover_contacts_dedupes_by_company() -> None:
    queue = FakeQueue()
    company, app = uuid.uuid4(), uuid.uuid4()
    assert await enqueue_discover_contacts(queue, company, app)
    assert not await enqueue_discover_contacts(queue, company)
    assert queue.jobs == {
        f"contacts:{company}": ("discover_contacts", (str(company), str(app))),
    }


async def test_enqueue_suggest_outreach_dedupes_by_application() -> None:
    queue = FakeQueue()
    app = uuid.uuid4()
    assert await enqueue_suggest_outreach(queue, app)
    assert not await enqueue_suggest_outreach(queue, app)
    assert queue.jobs == {f"suggest:{app}": ("suggest_outreach", (str(app),))}
