import itertools

import pytest
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from teky.db.models import Application, Event, OutreachDraft, ReviewItem
from teky.domain.applications import APPLICATION_TRANSITIONS, ApplicationStatus
from teky.domain.outreach import OUTREACH_TRANSITIONS, OutreachStatus
from teky.domain.state import InvalidTransition
from teky.services.workflow import (
    APPLICATION_REVIEWS,
    OUTREACH_REVIEWS,
    REASON_LIMIT,
    transition_application,
    transition_outreach,
)
from tests.factories import events_for, make_application, make_draft, reviews_for

pytestmark = pytest.mark.db

# Sorted: the targets are sets, and xdist workers must collect the same order.
APP_EDGES = [
    (src, dst) for src, targets in APPLICATION_TRANSITIONS.items() for dst in sorted(targets)
]
APP_NON_EDGES = [
    (src, dst)
    for src, dst in itertools.product(ApplicationStatus, repeat=2)
    if (src, dst) not in APP_EDGES
]
OUT_EDGES = [(src, dst) for src, targets in OUTREACH_TRANSITIONS.items() for dst in sorted(targets)]
OUT_NON_EDGES = [
    (src, dst)
    for src, dst in itertools.product(OutreachStatus, repeat=2)
    if (src, dst) not in OUT_EDGES
]


async def total_rows(db: AsyncSession) -> tuple[int | None, int | None]:
    events = await db.scalar(select(func.count()).select_from(Event))
    reviews = await db.scalar(select(func.count()).select_from(ReviewItem))
    return events, reviews


@pytest.mark.parametrize(("src", "dst"), APP_EDGES)
async def test_application_edge_writes_one_status_event(
    db: AsyncSession, src: ApplicationStatus, dst: ApplicationStatus
) -> None:
    app = await make_application(db, status=src)

    await transition_application(db, app, dst, reason="because", actor="tester")

    [event] = await events_for(db, app.id)
    assert event.entity_type == "application"
    assert event.kind == "status_changed"
    assert event.payload == {"from": src, "to": dst, "reason": "because", "actor": "tester"}
    stored = await db.scalar(select(Application.status).where(Application.id == app.id))
    assert stored is dst


@pytest.mark.parametrize(("src", "dst"), OUT_EDGES)
async def test_outreach_edge_writes_one_status_event(
    db: AsyncSession, src: OutreachStatus, dst: OutreachStatus
) -> None:
    draft = await make_draft(db, status=src)

    await transition_outreach(db, draft, dst, actor="tester")

    [event] = await events_for(db, draft.id)
    assert event.entity_type == "outreach"
    assert event.kind == "status_changed"
    assert event.payload == {"from": src, "to": dst, "reason": None, "actor": "tester"}
    stored = await db.scalar(select(OutreachDraft.status).where(OutreachDraft.id == draft.id))
    assert stored is dst


@pytest.mark.parametrize(("src", "dst"), APP_EDGES)
async def test_application_edge_opens_a_review_only_for_review_states(
    db: AsyncSession, src: ApplicationStatus, dst: ApplicationStatus
) -> None:
    app = await make_application(db, status=src)

    await transition_application(db, app, dst, reason="why")

    pending = await reviews_for(db, app.id)
    if dst in APPLICATION_REVIEWS:
        [item] = pending
        assert (item.kind, item.reason) == (APPLICATION_REVIEWS[dst], "why")
        [opened] = await events_for(db, item.id)
        assert opened.kind == "opened"
    else:
        assert pending == []


@pytest.mark.parametrize(("src", "dst"), APP_NON_EDGES)
async def test_invalid_application_move_changes_nothing(
    db: AsyncSession, src: ApplicationStatus, dst: ApplicationStatus
) -> None:
    app = await make_application(db, status=src)
    before = await total_rows(db)

    with pytest.raises(InvalidTransition):
        await transition_application(db, app, dst, reason="nope")

    assert await total_rows(db) == before
    row = (
        await db.execute(
            select(Application.status, Application.failure_reason, Application.submitted_at).where(
                Application.id == app.id
            )
        )
    ).one()
    assert tuple(row) == (src, None, None)


@pytest.mark.parametrize(("src", "dst"), OUT_NON_EDGES)
async def test_invalid_outreach_move_changes_nothing(
    db: AsyncSession, src: OutreachStatus, dst: OutreachStatus
) -> None:
    draft = await make_draft(db, status=src)
    before = await total_rows(db)

    with pytest.raises(InvalidTransition):
        await transition_outreach(db, draft, dst)

    assert await total_rows(db) == before
    row = (
        await db.execute(
            select(OutreachDraft.status, OutreachDraft.sent_at).where(OutreachDraft.id == draft.id)
        )
    ).one()
    assert tuple(row) == (src, None)


async def test_invalid_move_after_a_valid_one_keeps_the_valid_one(db: AsyncSession) -> None:
    app = await make_application(db)
    await transition_application(db, app, ApplicationStatus.MATCHED)

    with pytest.raises(InvalidTransition):
        await transition_application(db, app, ApplicationStatus.SUBMITTED)

    assert app.status is ApplicationStatus.MATCHED
    assert [e.payload["to"] for e in await events_for(db, app.id)] == ["matched"]


@pytest.mark.parametrize(
    "dst", [ApplicationStatus.FAILED, ApplicationStatus.NEEDS_HUMAN, ApplicationStatus.CAPTCHA]
)
async def test_failures_record_their_reason(db: AsyncSession, dst: ApplicationStatus) -> None:
    app = await make_application(db, status=ApplicationStatus.SUBMITTING)
    await transition_application(db, app, dst, reason="captcha")
    assert app.failure_reason == "captcha"


async def test_submission_is_timestamped(db: AsyncSession) -> None:
    app = await make_application(db, status=ApplicationStatus.SUBMITTING)
    await transition_application(db, app, ApplicationStatus.SUBMITTED)
    assert app.submitted_at is not None
    assert app.failure_reason is None


async def test_a_retried_submission_drops_the_old_failure_reason(db: AsyncSession) -> None:
    app = await make_application(db, status=ApplicationStatus.SUBMITTING)
    await transition_application(db, app, ApplicationStatus.FAILED, reason="timeout")
    for status in (
        ApplicationStatus.PENDING_REVIEW,
        ApplicationStatus.APPROVED,
        ApplicationStatus.SUBMITTING,
        ApplicationStatus.SUBMITTED,
    ):
        await transition_application(db, app, status)
    assert (app.status, app.failure_reason) == (ApplicationStatus.SUBMITTED, None)
    [failed, *_] = await events_for(db, app.id)
    assert failed.payload["reason"] == "timeout"


async def test_sending_is_timestamped(db: AsyncSession) -> None:
    draft = await make_draft(db, status=OutreachStatus.SENDING)
    await transition_outreach(db, draft, OutreachStatus.SENT)
    assert draft.sent_at is not None


async def test_transition_reads_the_current_row_not_a_stale_object(db: AsyncSession) -> None:
    app = await make_application(db)
    await db.execute(
        update(Application)
        .where(Application.id == app.id)
        .values(status=ApplicationStatus.MATCHED)
        .execution_options(synchronize_session=False)
    )
    assert app.status is ApplicationStatus.DISCOVERED

    await transition_application(db, app, ApplicationStatus.TAILORED)

    [event] = await events_for(db, app.id)
    assert event.payload["from"] == "matched"


async def test_outreach_review_opens_on_pending_review_only(db: AsyncSession) -> None:
    draft = await make_draft(db)
    await transition_outreach(db, draft, OutreachStatus.PENDING_REVIEW)
    [item] = await reviews_for(db, draft.id)
    assert item.kind is OUTREACH_REVIEWS[OutreachStatus.PENDING_REVIEW]


async def test_a_long_reason_is_clipped_everywhere_it_lands(db: AsyncSession) -> None:
    app = await make_application(db, status=ApplicationStatus.TAILORED)
    reason = "the form said: " + "x" * 5000

    await transition_application(db, app, ApplicationStatus.NEEDS_HUMAN, reason=reason)

    assert app.failure_reason is not None
    assert len(app.failure_reason) == REASON_LIMIT
    assert app.failure_reason.endswith("...")
    [item] = await reviews_for(db, app.id)
    assert item.reason == app.failure_reason
