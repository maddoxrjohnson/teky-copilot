import uuid
from http import HTTPStatus
from typing import Any

from fastapi import FastAPI, Request, status
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.exceptions import HTTPException

from teky.apply.profile import ProfileError, ProfileMissing
from teky.db.base import Base
from teky.domain.state import InvalidTransition
from teky.preferences import PreferencesError, PreferencesMissing
from teky.resume.importer import NotAPdf, PdfHasNoText, PdfTooLong, UploadTooLarge
from teky.services.applying import AnswersLocked, InvalidAnswer, NotRememberable
from teky.services.applying.propagate import UnknownGroup
from teky.services.copilot import NotQueued
from teky.services.descriptions import DescriptionRefused, DescriptionTooShort, NeedsDescription
from teky.services.listings import ListingUnreadable, NoJobForPage, NotAnApplyPage
from teky.services.open_questions import NothingToSplit, NotInGroup
from teky.services.outreach import (
    CannotDraft,
    DraftLocked,
    GmailSendBlocked,
    OutreachError,
    UnacknowledgedWarnings,
)
from teky.services.workflow import (
    JobClosed,
    MissingResume,
    NotSubmitted,
    PracticeApplication,
    ReviewAlreadyResolved,
)
from teky.storage.yaml_files import SaveFailed, UnsavableText

_UNIQUE_VIOLATION = "23505"
_FOREIGN_KEY_VIOLATION = "23503"


class NotFound(Exception):
    def __init__(self, entity: str, entity_id: uuid.UUID) -> None:
        super().__init__(f"{entity} {entity_id} not found")


class Conflict(Exception):
    def __init__(self, detail: str, **extra: Any) -> None:
        super().__init__(detail)
        # Extra fields for the error body, declared per route by an ErrorBody subclass.
        self.extra = extra


_DOMAIN_ERRORS: dict[type[Exception], tuple[int, str]] = {
    NotFound: (status.HTTP_404_NOT_FOUND, "not_found"),
    Conflict: (status.HTTP_409_CONFLICT, "conflict"),
    InvalidTransition: (status.HTTP_409_CONFLICT, "invalid_transition"),
    ReviewAlreadyResolved: (status.HTTP_409_CONFLICT, "already_resolved"),
    MissingResume: (status.HTTP_409_CONFLICT, "missing_resume"),
    NotSubmitted: (status.HTTP_409_CONFLICT, "not_submitted"),
    PracticeApplication: (status.HTTP_409_CONFLICT, "practice_application"),
    InvalidAnswer: (status.HTTP_422_UNPROCESSABLE_CONTENT, "invalid_answer"),
    NotRememberable: (status.HTTP_422_UNPROCESSABLE_CONTENT, "not_rememberable"),
    AnswersLocked: (status.HTTP_409_CONFLICT, "answers_locked"),
    UnknownGroup: (status.HTTP_404_NOT_FOUND, "not_found"),
    NotInGroup: (status.HTTP_404_NOT_FOUND, "not_found"),
    NothingToSplit: (status.HTTP_409_CONFLICT, "nothing_to_split"),
    PreferencesMissing: (status.HTTP_404_NOT_FOUND, "preferences_missing"),
    PreferencesError: (status.HTTP_500_INTERNAL_SERVER_ERROR, "preferences_invalid"),
    NotQueued: (status.HTTP_409_CONFLICT, "not_queued"),
    DescriptionRefused: (status.HTTP_409_CONFLICT, "description_refused"),
    DescriptionTooShort: (status.HTTP_422_UNPROCESSABLE_CONTENT, "description_too_short"),
    NeedsDescription: (status.HTTP_422_UNPROCESSABLE_CONTENT, "needs_description"),
    # Not a 409: the dashboard reads any 409 from creating as "already has an application".
    JobClosed: (status.HTTP_422_UNPROCESSABLE_CONTENT, "job_closed"),
    ListingUnreadable: (status.HTTP_422_UNPROCESSABLE_CONTENT, "listing_unreadable"),
    NotAnApplyPage: (status.HTTP_422_UNPROCESSABLE_CONTENT, "not_an_apply_page"),
    NoJobForPage: (status.HTTP_404_NOT_FOUND, "no_job_for_page"),
    ProfileMissing: (status.HTTP_404_NOT_FOUND, "profile_missing"),
    ProfileError: (status.HTTP_500_INTERNAL_SERVER_ERROR, "profile_invalid"),
    GmailSendBlocked: (status.HTTP_409_CONFLICT, "gmail_send_blocked"),
    DraftLocked: (status.HTTP_409_CONFLICT, "draft_locked"),
    CannotDraft: (status.HTTP_409_CONFLICT, "cannot_draft"),
    UnacknowledgedWarnings: (status.HTTP_409_CONFLICT, "unacknowledged_warnings"),
    OutreachError: (status.HTTP_409_CONFLICT, "outreach_error"),
    UnsavableText: (status.HTTP_422_UNPROCESSABLE_CONTENT, "unsavable"),
    SaveFailed: (status.HTTP_500_INTERNAL_SERVER_ERROR, "save_failed"),
    UploadTooLarge: (status.HTTP_413_CONTENT_TOO_LARGE, "too_large"),
    NotAPdf: (status.HTTP_422_UNPROCESSABLE_CONTENT, "not_pdf"),
    PdfTooLong: (status.HTTP_422_UNPROCESSABLE_CONTENT, "too_long"),
    PdfHasNoText: (status.HTTP_422_UNPROCESSABLE_CONTENT, "no_text"),
}


async def get_or_404[M: Base](session: AsyncSession, model: type[M], entity_id: uuid.UUID) -> M:
    obj = await session.get(model, entity_id)
    if obj is None:
        raise NotFound(model.__name__, entity_id)
    return obj


def _error(
    status_code: int,
    detail: str,
    code: str,
    extra: dict[str, Any] | None = None,
    headers: dict[str, str] | None = None,
) -> JSONResponse:
    body = {**jsonable_encoder(extra or {}), "detail": detail, "code": code}
    return JSONResponse(body, status_code=status_code, headers=headers)


async def _domain_error(_: Request, exc: Exception) -> JSONResponse:
    status_code, code = _DOMAIN_ERRORS[type(exc)]
    return _error(status_code, str(exc), code, getattr(exc, "extra", None))


async def _http_error(_: Request, exc: Exception) -> JSONResponse:
    assert isinstance(exc, HTTPException)
    code = HTTPStatus(exc.status_code).phrase.lower().replace(" ", "_")
    return _error(
        exc.status_code, str(exc.detail), code, headers=dict(exc.headers) if exc.headers else None
    )


async def _validation_error(_: Request, exc: Exception) -> JSONResponse:
    assert isinstance(exc, RequestValidationError)
    detail = "; ".join(
        f"{'.'.join(str(part) for part in err['loc'])}: {err['msg']}" for err in exc.errors()
    )
    return _error(status.HTTP_422_UNPROCESSABLE_CONTENT, detail, "validation_error")


async def _database_error(_: Request, exc: Exception) -> JSONResponse:
    assert isinstance(exc, DBAPIError)
    # Constraint violations here come from racing writers, so they are the client's to retry.
    if getattr(exc.orig, "pgcode", None) in (_UNIQUE_VIOLATION, _FOREIGN_KEY_VIOLATION):
        return _error(status.HTTP_409_CONFLICT, "the data changed concurrently", "conflict")
    return _error(status.HTTP_500_INTERNAL_SERVER_ERROR, "database error", "internal_error")


def register_error_handlers(app: FastAPI) -> None:
    for error in _DOMAIN_ERRORS:
        app.add_exception_handler(error, _domain_error)
    app.add_exception_handler(HTTPException, _http_error)
    app.add_exception_handler(RequestValidationError, _validation_error)
    app.add_exception_handler(DBAPIError, _database_error)
