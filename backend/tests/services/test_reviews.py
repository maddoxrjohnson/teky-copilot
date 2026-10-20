import itertools
import random

import pytest
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from teky.db.models import ReviewItem
from teky.domain.applications import APPLICATION_TRANSITIONS, ApplicationStatus
from teky.domain.enums import ReviewKind, ReviewStatus
from teky.domain.outreach import OutreachStatus
from teky.services.workflow import (
    APPLICATION_REVIEWS,
    MissingResume,
    ReviewAlreadyResolved,
    resolve_review,
    transition_application,
    transition_outreach,
)
from tests.factories import events_for, make_application, make_draft, reviews_for

pytestmark = pytest.mark.db

PENDING = ReviewStatus.PENDING


async def test_reentering_pending_review_keeps_a_single_pending_item(db: AsyncSession) -> None:
    app = await make_application(db, status=ApplicationStatus.TAILORED)
    for _ in range(3):
        await transition_application(db, app, ApplicationStatus.PENDING_REVIEW)
        assert len(await reviews_for(db, app.id, PENDING)) == 1
        await transition_application(db, app, ApplicationStatus.TAILORED, reason="edited")
        assert await reviews_for(db, app.id, PENDING) == []

    items = await reviews_for(db, app.id)
    assert len(items) == 3
    assert {i.status for i in items} == {ReviewStatus.DISMISSED}
    assert all(i.resolved_at is not None for i in items)


async def test_reentering_needs_human_keeps_a_single_pending_item(db: AsyncSession) -> None:
    app = await make_application(db, status=ApplicationStatus.TAILORED)
    for status in (
        ApplicationStatus.NEEDS_HUMAN,
        ApplicationStatus.FAILED,
        ApplicationStatus.PENDING_REVIEW,
        ApplicationStatus.APPROVED,
        ApplicationStatus.SUBMITTING,
    ):
        await transition_application(db, app, status)
    await transition_application(db, app, ApplicationStatus.NEEDS_HUMAN, reason="captcha again")

    [item] = await reviews_for(db, app.id, PENDING)
    assert (item.kind, item.reason) == (ReviewKind.NEEDS_HUMAN, "captcha again")


async def test_switching_review_kinds_dismisses_the_old_item(db: AsyncSession) -> None:
    app = await make_application(db, status=ApplicationStatus.TAILORED)
    await transition_application(db, app, ApplicationStatus.NEEDS_HUMAN)
    [stale] = await reviews_for(db, app.id, PENDING)

    await transition_application(db, app, ApplicationStatus.PENDING_REVIEW)

    [fresh] = await reviews_for(db, app.id, PENDING)
    assert fresh.kind is ReviewKind.APPLICATION
    assert stale.status is ReviewStatus.DISMISSED
    assert [e.kind for e in await events_for(db, stale.id)] == ["opened", "resolved"]


async def test_database_refuses_a_second_pending_item(db: AsyncSession) -> None:
    app = await make_application(db, status=ApplicationStatus.TAILORED)
    await transition_application(db, app, ApplicationStatus.PENDING_REVIEW)

    with pytest.raises(IntegrityError):
        async with db.begin_nested():
            db.add(ReviewItem(kind=ReviewKind.APPLICATION, subject_id=app.id))

    assert len(await reviews_for(db, app.id, PENDING)) == 1


@pytest.mark.parametrize(
    ("state", "decision", "expected"),
    [
        (ApplicationStatus.PENDING_REVIEW, ReviewStatus.APPROVED, ApplicationStatus.APPROVED),
        (ApplicationStatus.PENDING_REVIEW, ReviewStatus.REJECTED, ApplicationStatus.REJECTED),
        (ApplicationStatus.NEEDS_HUMAN, ReviewStatus.APPROVED, ApplicationStatus.APPROVED),
        (ApplicationStatus.NEEDS_HUMAN, ReviewStatus.REJECTED, ApplicationStatus.REJECTED),
    ],
)
async def test_application_decision_drives_the_application(
    db: AsyncSession, state: ApplicationStatus, decision: ReviewStatus, expected: ApplicationStatus
) -> None:
    app = await make_application(db, status=ApplicationStatus.TAILORED)
    await transition_application(db, app, state)
    [item] = await reviews_for(db, app.id, PENDING)

    resolved = await resolve_review(db, item, decision, notes="checked", actor="reviewer")

    assert resolved is item
    assert (item.status, item.notes) == (decision, "checked")
    assert item.resolved_at is not None
    assert app.status is expected
    assert await reviews_for(db, app.id, PENDING) == []

    *_, moved = await events_for(db, app.id)
    assert moved.payload == {
        "from": state,
        "to": expected,
        "reason": "checked",
        "actor": "reviewer",
    }
    [_, closed] = await events_for(db, item.id)
    assert closed.payload == {"status": decision, "actor": "reviewer"}


@pytest.mark.parametrize(
    ("decision", "expected"),
    [
        (ReviewStatus.APPROVED, OutreachStatus.APPROVED),
        (ReviewStatus.REJECTED, OutreachStatus.REJECTED),
    ],
)
async def test_outreach_decision_drives_the_draft(
    db: AsyncSession, decision: ReviewStatus, expected: OutreachStatus
) -> None:
    draft = await make_draft(db)
    await transition_outreach(db, draft, OutreachStatus.PENDING_REVIEW)
    [item] = await reviews_for(db, draft.id, PENDING)

    await resolve_review(db, item, decision)

    assert draft.status is expected
    assert item.status is decision
    assert [e.payload["to"] for e in await events_for(db, draft.id)] == ["pending_review", expected]


@pytest.mark.parametrize("decision", [ReviewStatus.PENDING, ReviewStatus.DISMISSED])
async def test_only_approve_or_reject_count_as_decisions(
    db: AsyncSession, decision: ReviewStatus
) -> None:
    app = await make_application(db, status=ApplicationStatus.TAILORED)
    await transition_application(db, app, ApplicationStatus.PENDING_REVIEW)
    [item] = await reviews_for(db, app.id, PENDING)
    events_before = len(await events_for(db, item.id))

    with pytest.raises(ValueError, match="approved or rejected"):
        await resolve_review(db, item, decision)

    assert item.status is PENDING
    assert app.status is ApplicationStatus.PENDING_REVIEW
    assert len(await events_for(db, item.id)) == events_before


async def test_a_resolved_review_cannot_be_decided_again(db: AsyncSession) -> None:
    app = await make_application(db, status=ApplicationStatus.TAILORED)
    await transition_application(db, app, ApplicationStatus.PENDING_REVIEW)
    [item] = await reviews_for(db, app.id, PENDING)
    await resolve_review(db, item, ReviewStatus.APPROVED)
    app_events = len(await events_for(db, app.id))

    with pytest.raises(ReviewAlreadyResolved):
        await resolve_review(db, item, ReviewStatus.REJECTED)

    assert (item.status, app.status) == (ReviewStatus.APPROVED, ApplicationStatus.APPROVED)
    assert len(await events_for(db, app.id)) == app_events


async def test_a_dismissed_review_cannot_be_decided(db: AsyncSession) -> None:
    app = await make_application(db, status=ApplicationStatus.TAILORED)
    await transition_application(db, app, ApplicationStatus.PENDING_REVIEW)
    [stale] = await reviews_for(db, app.id, PENDING)
    await transition_application(db, app, ApplicationStatus.TAILORED)

    with pytest.raises(ReviewAlreadyResolved):
        await resolve_review(db, stale, ReviewStatus.APPROVED)
    assert app.status is ApplicationStatus.TAILORED


@pytest.mark.parametrize("seed", range(12))
async def test_random_walks_keep_reviews_in_step_with_status(db: AsyncSession, seed: int) -> None:
    rng = random.Random(seed)
    app = await make_application(db, resume=True)
    moves = 0

    for _ in range(30):
        pending = await reviews_for(db, app.id, PENDING)
        expected_kind = APPLICATION_REVIEWS.get(app.status)
        assert [i.kind for i in pending] == ([expected_kind] if expected_kind else [])

        options = sorted(APPLICATION_TRANSITIONS[app.status])
        if not options:
            break
        if pending and rng.random() < 0.5:
            decision = rng.choice([ReviewStatus.APPROVED, ReviewStatus.REJECTED])
            await resolve_review(db, pending[0], decision)
        else:
            await transition_application(db, app, rng.choice(options))
        moves += 1

    events = await events_for(db, app.id)
    assert len(events) == moves
    for before, after in itertools.pairwise(events):
        assert before.payload["to"] == after.payload["from"]


async def test_approving_needs_a_resume(db: AsyncSession) -> None:
    app = await make_application(db, status=ApplicationStatus.MATCHED)
    await transition_application(db, app, ApplicationStatus.NEEDS_HUMAN)
    [item] = await reviews_for(db, app.id, PENDING)

    with pytest.raises(MissingResume):
        await resolve_review(db, item, ReviewStatus.APPROVED)

    await resolve_review(db, item, ReviewStatus.REJECTED)
    assert app.status is ApplicationStatus.REJECTED
