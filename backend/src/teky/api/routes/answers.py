from fastapi import APIRouter, HTTPException, Response, status

from teky.api.deps import SettingsDep
from teky.api.errors import Conflict
from teky.api.schemas.answers import AnswerIn, QuestionOut, QuestionsOut, RememberedOut
from teky.api.schemas.common import ErrorBody
from teky.apply.answers.questionnaire import (
    BY_ID,
    LATEST,
    QUESTIONS,
    RELOCATE,
    InvalidValue,
    Question,
    current_answer,
    with_answer,
)
from teky.apply.answers.questionnaire import status as question_status
from teky.apply.answers.remember import remembered
from teky.apply.profile import Profile, load_profile
from teky.storage.yaml_files import locked, write_yaml

router = APIRouter(tags=["answers"])


def _out(profile: Profile, question: Question) -> QuestionOut:
    return QuestionOut(
        id=question.id,
        prompt=question.prompt,
        kind=question.kind,
        options=list(question.options),
        suggested=question.suggested,
        hint=question.hint,
        added=question.added,
        status=question_status(profile, question),
        answer=current_answer(profile, question),
        can_ask_each_time=question.id != RELOCATE,
    )


# Sync routes, so the file read and write run in the threadpool rather than on the event loop.
@router.get(
    "/answers/questions",
    responses={
        status.HTTP_404_NOT_FOUND: {"model": ErrorBody},
        status.HTTP_500_INTERNAL_SERVER_ERROR: {"model": ErrorBody},
    },
)
def get_questions(settings: SettingsDep, response: Response) -> QuestionsOut:
    profile = load_profile(settings.profile_path)
    questions = [_out(profile, q) for q in QUESTIONS]
    response.headers["Cache-Control"] = "no-store"
    return QuestionsOut(
        questions=questions,
        unanswered=sum(q.status == "unanswered" for q in questions),
        latest=LATEST,
        remembered=[
            RememberedOut(wording=e.patterns[0], answer=e.answer)
            for e in remembered(profile.answer_bank)
        ],
    )


@router.delete(
    "/answers/remembered",
    status_code=status.HTTP_204_NO_CONTENT,
    responses={
        status.HTTP_404_NOT_FOUND: {"model": ErrorBody},
        status.HTTP_409_CONFLICT: {"model": ErrorBody},
        status.HTTP_500_INTERNAL_SERVER_ERROR: {"model": ErrorBody},
    },
)
def delete_remembered(settings: SettingsDep, wording: str) -> None:
    """Forget an answer saved from review, so forms asking that wording stop getting it."""
    if settings.demo:
        raise Conflict("the demo can't save changes")
    with locked(settings.profile_path):
        profile = load_profile(settings.profile_path)
        saved = remembered(profile.answer_bank)
        bank = [e for e in profile.answer_bank if e not in saved or e.patterns[0] != wording]
        if len(bank) == len(profile.answer_bank):
            raise HTTPException(status.HTTP_404_NOT_FOUND, f"no answer remembered for {wording!r}")
        write_yaml(settings.profile_path, profile.model_copy(update={"answer_bank": bank}))


@router.put(
    "/answers/{question_id}",
    responses={
        status.HTTP_404_NOT_FOUND: {"model": ErrorBody},
        status.HTTP_409_CONFLICT: {"model": ErrorBody},
        status.HTTP_500_INTERNAL_SERVER_ERROR: {"model": ErrorBody},
    },
)
def put_answer(
    settings: SettingsDep, question_id: str, body: AnswerIn, response: Response
) -> QuestionOut:
    if settings.demo:
        raise Conflict("the demo can't save changes")
    question = BY_ID.get(question_id)
    if question is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, f"no question {question_id!r}")
    # Two saves at once would each write back the profile without the other's answer.
    with locked(settings.profile_path):
        profile = load_profile(settings.profile_path)
        try:
            saved = with_answer(profile, question, body.answer, ask_each_time=body.ask_each_time)
        except InvalidValue as exc:
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, str(exc)) from exc
        write_yaml(settings.profile_path, saved)
    response.headers["Cache-Control"] = "no-store"
    return _out(saved, question)
