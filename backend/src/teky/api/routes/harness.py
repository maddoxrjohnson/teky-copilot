"""What a practice harness (another Teky install) syncs with a hosted Teky. Access lets its
service token reach these routes and no others."""

from fastapi import APIRouter, Response

from teky.api.deps import SessionDep, SettingsDep
from teky.api.errors import Conflict
from teky.api.schemas.harness import (
    HarnessAccountIn,
    HarnessAccountOut,
    HarnessAccountState,
    HarnessSyncOut,
)
from teky.apply.profile import BankAnswer, load_profile
from teky.config import Settings
from teky.ingest.tokens import TokenCipher, TokenStoreError
from teky.services.ats_accounts import list_accounts, sync_account

router = APIRouter(prefix="/harness", tags=["harness"])

UNDECRYPTABLE = (
    "a stored password can't be decrypted; TEKY_SECRET_KEY changed? set the old one as "
    "TEKY_PREVIOUS_SECRET_KEY and run `teky secrets rotate`"
)


def _cipher(settings: Settings) -> TokenCipher:
    try:
        return TokenCipher(settings)
    except TokenStoreError as exc:
        raise Conflict(str(exc)) from exc


@router.get("/accounts")
async def get_accounts(
    session: SessionDep, settings: SettingsDep, response: Response
) -> list[HarnessAccountOut]:
    cipher = _cipher(settings)
    try:
        out = [
            HarnessAccountOut(
                tenant=a.tenant,
                provider=a.provider,
                email=a.email,
                password=cipher.decrypt(a.encrypted_password),
                verified_at=a.verified_at,
                link_opened_at=a.link_opened_at,
                last_used_at=a.last_used_at,
                created_at=a.created_at,
                password_reset_at=a.password_reset_at,
                verify_resent_at=a.verify_resent_at,
            )
            for a in await list_accounts(session)
        ]
    except TokenStoreError as exc:
        raise Conflict(UNDECRYPTABLE) from exc
    response.headers["Cache-Control"] = "no-store"
    return out


@router.post("/accounts")
async def post_account(
    session: SessionDep, settings: SettingsDep, account: HarnessAccountIn
) -> HarnessSyncOut:
    cipher = _cipher(settings)
    try:
        result, row = await sync_account(session, cipher, **account.model_dump())
    except TokenStoreError as exc:
        raise Conflict(UNDECRYPTABLE) from exc
    return HarnessSyncOut(result=result, account=HarnessAccountState.model_validate(row))


# Sync, so the file read runs in the threadpool rather than on the event loop.
@router.get("/answers")
def get_answers(settings: SettingsDep, response: Response) -> list[BankAnswer]:
    response.headers["Cache-Control"] = "no-store"
    return load_profile(settings.profile_path).answer_bank
