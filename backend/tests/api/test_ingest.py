import uuid

import httpx
import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from teky.domain.enums import EntityType
from teky.services.events import record_event
from teky.services.ingestion import IngestionReport, RunStatus
from tests.fakes import FakeQueue

pytestmark = pytest.mark.db


async def test_run_enqueues_one_manual_ingest(client: httpx.AsyncClient, queue: FakeQueue) -> None:
    first = await client.post("/api/ingest/run")
    again = await client.post("/api/ingest/run")

    assert first.status_code == again.status_code == 202
    assert (first.json(), again.json()) == ({"queued": True}, {"queued": False})
    assert queue.jobs == {"ingest_now": ("ingest_now", ())}


async def test_runs_lists_reports_newest_first(client: httpx.AsyncClient, db: AsyncSession) -> None:
    older = IngestionReport()
    older.counts.applied = 2
    newer = IngestionReport(status=RunStatus.FAILED)
    newer.add_error("setup", RuntimeError("no preferences"))
    for report in (older, newer):
        report.finished_at = report.started_at
        record_event(db, EntityType.INGEST_RUN, report.run_id, "run", report.payload())
        await db.flush()
    record_event(db, EntityType.JOB, uuid.uuid4(), "discovered")

    resp = await client.get("/api/ingest/runs")

    assert resp.status_code == 200
    body = resp.json()
    assert body["total"] == 2
    latest, previous = body["items"]
    assert (latest["run_id"], latest["status"]) == (str(newer.run_id), "failed")
    assert latest["errors"] == ["setup: RuntimeError: no preferences"]
    assert (previous["run_id"], previous["counts"]["applied"]) == (str(older.run_id), 2)


async def test_runs_say_when_alert_emails_were_off(
    client: httpx.AsyncClient, db: AsyncSession
) -> None:
    off = IngestionReport(alert_emails=False)
    # Recorded before the switch existed, when alerts were always read.
    old = IngestionReport()
    for report in (old, off):
        report.finished_at = report.started_at
        payload = report.payload()
        if report is old:
            del payload["alert_emails"]
        record_event(db, EntityType.INGEST_RUN, report.run_id, "run", payload)
        await db.flush()

    latest, previous = (await client.get("/api/ingest/runs")).json()["items"]

    assert (latest["alert_emails"], latest["errors"]) == (False, [])
    assert previous["alert_emails"] is True
