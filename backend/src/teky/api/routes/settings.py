from fastapi import APIRouter, status

from teky.api.deps import SettingsDep
from teky.api.schemas.common import ErrorBody
from teky.api.schemas.settings import SettingsOut
from teky.preferences import Preferences, PreferencesError, load_preferences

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
def get_app_settings(settings: SettingsDep) -> SettingsOut:
    try:
        caps = load_preferences(settings.preferences_path).daily_caps
    except PreferencesError:
        caps = None
    return SettingsOut(
        **settings.model_dump(include=set(SettingsOut.model_fields)),
        daily_caps=caps,
        llm_configured=settings.anthropic_api_key is not None,
    )
