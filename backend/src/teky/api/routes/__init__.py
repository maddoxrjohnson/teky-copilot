from fastapi import APIRouter

from teky.api.routes import (
    analytics,
    answers,
    applications,
    companies,
    contacts,
    copilot,
    events,
    gmail,
    harness,
    ingest,
    jobs,
    onboarding,
    outreach,
    questions,
    ratings,
    resume,
    reviews,
    settings,
    watchlist,
)
from teky.api.schemas.common import ErrorBody

_ERRORS = {code: {"model": ErrorBody} for code in (404, 409, 422)}

api_router = APIRouter(prefix="/api", responses=_ERRORS)  # type: ignore[arg-type]
for module in (
    companies,
    contacts,
    jobs,
    applications,
    reviews,
    outreach,
    resume,
    events,
    ingest,
    settings,
    answers,
    onboarding,
    gmail,
    copilot,
    analytics,
    watchlist,
    harness,
    ratings,
    questions,
):
    api_router.include_router(module.router)
