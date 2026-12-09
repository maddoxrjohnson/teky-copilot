import asyncio

from fastapi import APIRouter, Response, status

from teky.api.deps import SessionDep, SettingsDep
from teky.api.schemas.common import ErrorBody
from teky.apply.profile import ProfileMissing, load_profile
from teky.services.open_questions import OpenQuestions, open_questions

router = APIRouter(prefix="/questions", tags=["questions"])


@router.get(
    "/open",
    responses={
        status.HTTP_500_INTERNAL_SERVER_ERROR: {"model": ErrorBody},
    },
)
async def list_open_questions(
    session: SessionDep, settings: SettingsDep, response: Response
) -> OpenQuestions:
    response.headers["Cache-Control"] = "no-store"
    try:
        profile = await asyncio.to_thread(load_profile, settings.profile_path)
    except ProfileMissing:
        # A new Teky has no profile yet: an empty list for the page, not an error.
        return OpenQuestions(groups=[], barred=[])
    return await open_questions(session, profile, settings.apply_min_confidence)
