import uuid
from typing import Any, Protocol


class JobQueue(Protocol):
    async def enqueue_job(
        self, function: str, *args: Any, _job_id: str | None = None
    ) -> object | None: ...


async def enqueue_tailor(queue: JobQueue, application_id: uuid.UUID) -> bool:
    """Return False when a tailor job for this application is already queued or running."""
    # The job id dedupes double clicks; the task keeps no result, so the id frees up once it ends.
    job = await queue.enqueue_job("tailor", str(application_id), _job_id=f"tailor:{application_id}")
    return job is not None


async def enqueue_prepare(queue: JobQueue, application_id: uuid.UUID) -> bool:
    job = await queue.enqueue_job(
        "prepare_application", str(application_id), _job_id=f"prepare:{application_id}"
    )
    return job is not None


async def enqueue_submit(queue: JobQueue, application_id: uuid.UUID) -> bool:
    job = await queue.enqueue_job(
        "submit_application", str(application_id), _job_id=f"submit:{application_id}"
    )
    return job is not None


async def enqueue_handoff(queue: JobQueue, application_id: uuid.UUID) -> bool:
    job = await queue.enqueue_job(
        "handoff_application", str(application_id), _job_id=f"handoff:{application_id}"
    )
    return job is not None


async def enqueue_ingest_now(queue: JobQueue) -> bool:
    """Return False when a manual run is already queued or running."""
    job = await queue.enqueue_job("ingest_now", _job_id="ingest_now")
    return job is not None


async def enqueue_discover_contacts(
    queue: JobQueue, company_id: uuid.UUID, application_id: uuid.UUID | None = None
) -> bool:
    """Return False when discovery for this company is already queued or running."""
    job = await queue.enqueue_job(
        "discover_contacts",
        str(company_id),
        str(application_id) if application_id else None,
        _job_id=f"contacts:{company_id}",
    )
    return job is not None


async def enqueue_suggest_outreach(queue: JobQueue, application_id: uuid.UUID) -> bool:
    job = await queue.enqueue_job(
        "suggest_outreach", str(application_id), _job_id=f"suggest:{application_id}"
    )
    return job is not None


async def enqueue_rescore(queue: JobQueue, job_id: uuid.UUID) -> bool:
    """Return False when a rescore of this job is already queued or running."""
    job = await queue.enqueue_job("rescore_job", str(job_id), _job_id=f"rescore:{job_id}")
    return job is not None


async def enqueue_import_resume(queue: JobQueue, sha256: str) -> bool:
    """Return False when this same upload is already being read."""
    job = await queue.enqueue_job("import_resume", sha256, _job_id=f"import_resume:{sha256}")
    return job is not None
