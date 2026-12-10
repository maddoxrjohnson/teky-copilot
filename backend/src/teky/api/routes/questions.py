import asyncio
import uuid

from fastapi import APIRouter, Response, status
from pydantic import BaseModel

from teky.api.deps import SessionDep, SettingsDep
from teky.api.errors import Conflict
from teky.api.schemas.common import ErrorBody
from teky.apply.profile import ProfileMissing, load_profile
from teky.services.applying.propagate import Propagated, UnknownGroup, Value, answer_group
from teky.services.open_questions import NotInGroup, OpenQuestions, open_questions, split_off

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
    return await open_questions(
        session, profile, settings.apply_min_confidence, by_meaning=settings.reuse_by_meaning
    )


class GroupAnswer(BaseModel):
    value: Value


@router.post(
    "/{group}/answer",
    responses={
        status.HTTP_404_NOT_FOUND: {"model": ErrorBody},
        status.HTTP_409_CONFLICT: {"model": ErrorBody},
        status.HTTP_422_UNPROCESSABLE_CONTENT: {"model": ErrorBody},
    },
)
async def post_group_answer(
    session: SessionDep, settings: SettingsDep, group: str, body: GroupAnswer
) -> Propagated:
    """Answer one question on every waiting form where it's still open. A choice is copied only
    where it is one of that form's options."""
    if settings.demo:
        raise Conflict("the demo can't copy answers between applications")
    try:
        profile = await asyncio.to_thread(load_profile, settings.profile_path)
    except ProfileMissing:
        raise UnknownGroup(group) from None
    return await answer_group(
        session,
        group,
        body.value,
        profile,
        settings.apply_min_confidence,
        by_meaning=settings.reuse_by_meaning,
    )


class SplitMember(BaseModel):
    application_id: uuid.UUID
    field_key: str


@router.post(
    "/{group}/split",
    status_code=status.HTTP_204_NO_CONTENT,
    responses={
        status.HTTP_404_NOT_FOUND: {"model": ErrorBody},
        status.HTTP_409_CONFLICT: {"model": ErrorBody},
    },
)
async def post_group_split(
    session: SessionDep, settings: SettingsDep, group: str, body: SplitMember
) -> None:
    """He says this one isn't the same question: its wording leaves the group for good."""
    if settings.demo:
        raise Conflict("the demo can't change which questions are the same")
    try:
        profile = await asyncio.to_thread(load_profile, settings.profile_path)
    except ProfileMissing:
        raise NotInGroup(group) from None
    await split_off(
        session,
        group,
        body.application_id,
        body.field_key,
        profile=profile,
        min_confidence=settings.apply_min_confidence,
        by_meaning=settings.reuse_by_meaning,
    )
