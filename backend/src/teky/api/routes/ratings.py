import uuid
from datetime import UTC, datetime
from typing import Annotated

from fastapi import APIRouter, Query

from teky.api.deps import SessionDep, SettingsDep
from teky.api.errors import get_or_404
from teky.api.schemas.jobs import JobOut
from teky.api.schemas.ratings import NextToRate, RateJob, RatingIn, RatingOut
from teky.db.models import Job
from teky.domain.enums import RatingSource
from teky.preferences import load_preferences
from teky.services import ratings

router = APIRouter(tags=["ratings"])

# The page sends every id it passed over; the oldest ones can come round again.
SKIP_KEPT = 50


@router.get("/ratings/next")
async def get_next_to_rate(
    session: SessionDep,
    settings: SettingsDep,
    skip: Annotated[list[uuid.UUID] | None, Query()] = None,
) -> NextToRate:
    """The next job to rate by hand, for checking the scorer; skip ids the page has passed over."""
    min_fit = load_preferences(settings.preferences_path).min_fit_score
    rated = await ratings.manual_count(session)
    picked = await ratings.next_to_rate(
        session, min_fit=min_fit, skip=(skip or [])[-SKIP_KEPT:], rated=rated
    )
    target = ratings.SEED_SIZE
    if picked is None:
        return NextToRate(job=None, band=None, rated=rated, target=target)
    job, band = picked
    reasons, red_flags = await ratings.score_notes(session, job.id)
    description = job.description if job.description and job.description.strip() else None
    rate_job = RateJob(
        **JobOut.model_validate(job).model_dump(),
        company_name=job.company.name,
        description=description,
        reasons=reasons,
        red_flags=red_flags,
    )
    return NextToRate(job=rate_job, band=band, rated=rated, target=target)


@router.put("/jobs/{job_id}/rating")
async def put_rating(session: SessionDep, job_id: uuid.UUID, body: RatingIn) -> RatingOut:
    await get_or_404(session, Job, job_id)
    rating = await ratings.save_rating(
        session,
        job_id,
        verdict=body.verdict,
        reason=body.reason,
        source=RatingSource.MANUAL,
        now=datetime.now(UTC),
    )
    return RatingOut.model_validate(rating)
