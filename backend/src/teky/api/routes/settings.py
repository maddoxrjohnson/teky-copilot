from datetime import UTC, datetime

from fastapi import APIRouter, status
from pydantic import SecretStr

from teky.api.deps import SessionDep, SettingsDep
from teky.api.schemas.common import ErrorBody
from teky.api.schemas.settings import GmailStatusOut, SettingsOut
from teky.config import secret_value
from teky.preferences import Preferences, PreferencesError, load_preferences
from teky.services.gmail_access import gmail_status
from teky.services.outreach import send_blocker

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
        llm_configured=settings.anthropic_api_key is not None,
        brave_configured=_has(settings.brave_api_key),
        github_configured=_has(settings.github_token),
        hunter_configured=_has(settings.hunter_api_key),
        gmail_send_blocker=await send_blocker(session),
        gmail=GmailStatusOut(
            connected=gmail.connected,
            connected_at=gmail.connected_at,
            expires_at=gmail.expires_at,
            expired=gmail.expired,
            expires_soon=gmail.expires_soon(now),
        ),
    )


def _has(key: SecretStr | None) -> bool:
    return secret_value(key) is not None
