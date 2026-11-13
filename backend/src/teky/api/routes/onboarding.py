from collections.abc import Callable

from fastapi import APIRouter
from sqlalchemy import exists, select
from starlette.concurrency import run_in_threadpool

from teky.api.deps import SessionDep, SettingsDep
from teky.api.schemas.onboarding import OnboardingOut
from teky.apply.profile import ProfileError, load_profile
from teky.db.models import CopilotPairing
from teky.preferences import PreferencesError, load_preferences
from teky.resume.models import MasterResumeError, read_master
from teky.services.gmail_access import gmail_status

router = APIRouter(tags=["onboarding"])


@router.get("/onboarding")
async def get_onboarding(session: SessionDep, settings: SettingsDep) -> OnboardingOut:
    gmail = await gmail_status(session, settings)
    paired = await session.scalar(select(exists().where(CopilotPairing.revoked_at.is_(None))))
    return OnboardingOut(
        resume=await run_in_threadpool(
            _loads, lambda: read_master(settings.resume_path), MasterResumeError
        ),
        profile=await run_in_threadpool(
            _loads, lambda: load_profile(settings.profile_path), ProfileError
        ),
        preferences=await run_in_threadpool(
            _loads, lambda: load_preferences(settings.preferences_path), PreferencesError
        ),
        gmail=gmail.connected and not gmail.expired,
        extension=bool(paired),
    )


def _loads(load: Callable[[], object], error: type[Exception]) -> bool:
    try:
        load()
    except error:
        return False
    return True
