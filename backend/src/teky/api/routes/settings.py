import uuid
from datetime import UTC, datetime

from fastapi import APIRouter, Response, status
from pydantic import SecretStr

from teky.api.deps import SessionDep, SettingsDep
from teky.api.errors import Conflict, NotFound
from teky.api.schemas.common import ErrorBody
from teky.api.schemas.settings import AtsAccountOut, AtsPasswordOut, GmailStatusOut, SettingsOut
from teky.apply import windows_chrome
from teky.apply.profile import Profile, load_profile
from teky.config import Settings, secret_value
from teky.ingest.tokens import TokenCipher, TokenStoreError
from teky.preferences import Preferences, PreferencesError, load_preferences
from teky.services.ats_accounts import list_accounts, mark_fixed, reveal_password
from teky.services.gmail_access import gmail_status
from teky.services.notifications import gmail_connect_link
from teky.services.outreach import send_blocker
from teky.storage.yaml_files import write_yaml

router = APIRouter(tags=["settings"])


@router.get(
    "/preferences",
    responses={
        status.HTTP_404_NOT_FOUND: {"model": ErrorBody},
        status.HTTP_500_INTERNAL_SERVER_ERROR: {"model": ErrorBody},
    },
)
def get_preferences(settings: SettingsDep) -> Preferences:
    return load_preferences(settings.preferences_path)


# Sync routes, so the file write runs in the threadpool rather than on the event loop.
@router.put(
    "/preferences",
    responses={
        status.HTTP_409_CONFLICT: {"model": ErrorBody},
        status.HTTP_500_INTERNAL_SERVER_ERROR: {"model": ErrorBody},
    },
)
def put_preferences(settings: SettingsDep, prefs: Preferences) -> Preferences:
    _refuse_in_demo(settings)
    write_yaml(settings.preferences_path, prefs)
    return prefs


@router.get(
    "/profile",
    responses={
        status.HTTP_404_NOT_FOUND: {"model": ErrorBody},
        status.HTTP_500_INTERNAL_SERVER_ERROR: {"model": ErrorBody},
    },
)
def get_profile(settings: SettingsDep, response: Response) -> Profile:
    response.headers["Cache-Control"] = "no-store"
    return load_profile(settings.profile_path)


@router.put(
    "/profile",
    responses={
        status.HTTP_409_CONFLICT: {"model": ErrorBody},
        status.HTTP_500_INTERNAL_SERVER_ERROR: {"model": ErrorBody},
    },
)
def put_profile(settings: SettingsDep, profile: Profile, response: Response) -> Profile:
    _refuse_in_demo(settings)
    write_yaml(settings.profile_path, profile)
    response.headers["Cache-Control"] = "no-store"
    return profile


def _refuse_in_demo(settings: Settings) -> None:
    # The demo reads the repo's example files, which a save would overwrite.
    if settings.demo:
        raise Conflict("the demo can't save changes")


@router.get("/settings")
async def get_app_settings(session: SessionDep, settings: SettingsDep) -> SettingsOut:
    try:
        prefs: Preferences | None = load_preferences(settings.preferences_path)
    except PreferencesError:
        prefs = None
    now = datetime.now(UTC)
    gmail = await gmail_status(session, settings, now)
    return SettingsOut(
        **settings.model_dump(include=set(SettingsOut.model_fields)),
        daily_caps=prefs.daily_caps if prefs else None,
        outreach=prefs.outreach if prefs else None,
        timezone=prefs.timezone if prefs else None,
        alert_emails=prefs.discovery.alert_emails if prefs else None,
        llm_configured=settings.anthropic_api_key is not None,
        brave_configured=_has(settings.brave_api_key),
        github_configured=_has(settings.github_token),
        hunter_configured=_has(settings.hunter_api_key),
        gmail_send_blocker=await send_blocker(session),
        handoff_available=windows_chrome.can_open_window(settings),
        gmail=GmailStatusOut(
            connected=gmail.connected,
            connected_at=gmail.connected_at,
            expires_at=gmail.expires_at,
            expired=gmail.expired,
            expires_soon=gmail.expires_soon(now),
            connect_url=gmail_connect_link(settings),
        ),
    )


def _has(key: SecretStr | None) -> bool:
    return secret_value(key) is not None


@router.get("/settings/ats-accounts")
async def get_ats_accounts(session: SessionDep) -> list[AtsAccountOut]:
    return [AtsAccountOut.model_validate(a) for a in await list_accounts(session)]


@router.post("/settings/ats-accounts/{account_id}/fixed")
async def post_ats_account_fixed(session: SessionDep, account_id: uuid.UUID) -> AtsAccountOut:
    account = await mark_fixed(session, account_id)
    if account is None:
        raise NotFound("AtsAccount", account_id)
    await session.commit()
    return AtsAccountOut.model_validate(account)


# A POST, so it takes JSON only and a page elsewhere can't so much as trigger it.
@router.post("/settings/ats-accounts/{account_id}/password")
async def post_ats_password(
    session: SessionDep, settings: SettingsDep, account_id: uuid.UUID, response: Response
) -> AtsPasswordOut:
    try:
        cipher = TokenCipher(settings)
    except TokenStoreError as exc:
        raise Conflict(str(exc)) from exc
    try:
        password = await reveal_password(session, cipher, account_id)
    except TokenStoreError as exc:
        # The token's message points at `teky auth gmail`, which can't bring a password back.
        raise Conflict(
            "the stored password can't be decrypted; TEKY_SECRET_KEY changed? set the old one "
            "as TEKY_PREVIOUS_SECRET_KEY and run `teky secrets rotate`"
        ) from exc
    if password is None:
        raise NotFound("AtsAccount", account_id)
    response.headers["Cache-Control"] = "no-store"
    return AtsPasswordOut(password=password)
