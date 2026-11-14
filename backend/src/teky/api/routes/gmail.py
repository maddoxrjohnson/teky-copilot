import asyncio
import hmac
import json
import re
import secrets
from typing import Any, Literal

from fastapi import APIRouter, Request, Response, status
from fastapi.responses import PlainTextResponse, RedirectResponse

from teky.api.deps import SessionDep, SettingsDep
from teky.config import Settings
from teky.ingest.gmail import GmailAuthError, finish_web_flow, save_credentials, web_flow
from teky.ingest.tokens import TokenCipher, TokenStoreError

router = APIRouter(prefix="/gmail", tags=["gmail"])

COOKIE = "teky_gmail_oauth"
COOKIE_PATH = "/api/gmail"
STATE_SECONDS = 600
STALE = (
    "This Gmail sign-in is stale or wasn't started here; start again from Settings or the setup "
    "page."
)
DEMO = "the demo doesn't connect to Gmail"
# Google's error codes, so a crafted link can't put its own words on Teky's page.
_ERROR_CODE = re.compile(r"[a-z_]{1,40}")
# Where the browser lands afterwards: the page that started, never one named by the callback.
ReturnPage = Literal["settings", "onboarding"]
_PLACE: dict[ReturnPage, str] = {"settings": "Settings", "onboarding": "the setup page"}

_PLAIN = {"content": {"text/plain": {}}, "description": "A plain-text explanation"}
_RESPONSES: dict[int | str, dict[str, Any]] = {
    status.HTTP_400_BAD_REQUEST: _PLAIN,
    status.HTTP_409_CONFLICT: _PLAIN,
}


def _plain(detail: str, code: int = status.HTTP_400_BAD_REQUEST) -> PlainTextResponse:
    resp = PlainTextResponse(detail, status_code=code)
    resp.delete_cookie(COOKIE, path=COOKIE_PATH)
    return resp


@router.get(
    "/connect",
    response_class=RedirectResponse,
    status_code=status.HTTP_302_FOUND,
    responses=_RESPONSES,
)
async def connect_gmail(settings: SettingsDep, then: ReturnPage = "settings") -> Response:
    """Send the browser to Google's consent screen."""
    if settings.demo:
        return _plain(DEMO, status.HTTP_409_CONFLICT)
    # 86 URL-safe characters, inside PKCE's 43 to 128.
    verifier = secrets.token_urlsafe(64)
    try:
        cipher = TokenCipher(settings)
        flow = web_flow(settings, code_verifier=verifier)
    except (GmailAuthError, TokenStoreError) as exc:
        return _plain(str(exc))
    nonce = secrets.token_urlsafe(32)
    # The verifier rides in the encrypted state, so nothing is kept server side between the two
    # requests; the cookie ties the state to the browser that started.
    state = cipher.encrypt(
        json.dumps({"nonce": nonce, "verifier": verifier, "then": then})
    ).decode()
    url, _ = flow.authorization_url(access_type="offline", prompt="consent", state=state)
    resp = RedirectResponse(url, status_code=status.HTTP_302_FOUND)
    resp.set_cookie(
        COOKIE,
        nonce,
        max_age=STATE_SECONDS,
        path=COOKIE_PATH,
        secure=settings.public_url.startswith("https://"),
        httponly=True,
        samesite="lax",
    )
    return resp


@router.get("/callback", response_class=RedirectResponse, responses=_RESPONSES)
async def gmail_callback(
    request: Request,
    session: SessionDep,
    settings: SettingsDep,
    *,
    code: str | None = None,
    state: str | None = None,
    error: str | None = None,
) -> Response:
    """Where Google sends the browser back; saves the token and returns to the page that
    started."""
    if settings.demo:
        return _plain(DEMO, status.HTTP_409_CONFLICT)
    if error is not None:
        shown = f" ({error})" if _ERROR_CODE.fullmatch(error) else ""
        place = _place(settings, state, request.cookies.get(COOKIE))
        return _plain(
            f"Google says you didn't give Teky access{shown}; connect again from {place} when "
            "you're ready."
        )
    checked = _checked(settings, state, request.cookies.get(COOKIE), code)
    if isinstance(checked, str):
        return _plain(checked)
    cipher, verifier, then, code = checked
    try:
        credentials = await asyncio.to_thread(finish_web_flow, settings, code, verifier)
    except GmailAuthError as exc:
        return _plain(f"{exc}; start again from {_PLACE[then]}.")
    await save_credentials(session, cipher, credentials, consented=True)
    resp = RedirectResponse(
        f"{settings.web_origin}/{then}?gmail=connected", status_code=status.HTTP_302_FOUND
    )
    resp.delete_cookie(COOKIE, path=COOKIE_PATH)
    return resp


def _checked(
    settings: Settings, state: str | None, nonce: str | None, code: str | None
) -> tuple[TokenCipher, str, ReturnPage, str] | str:
    """Cipher, PKCE verifier, return page and code for a callback that may go ahead, else why it
    may not."""
    try:
        cipher = TokenCipher(settings)
    except TokenStoreError as exc:
        return str(exc)
    if nonce is None:
        # The cookie belongs to the address that started; Google returns to public_url.
        return f"{STALE} Open Teky at {settings.public_url} if you used another address."
    sealed = _sealed(cipher, state, nonce)
    if sealed is None or not code:
        return STALE
    verifier, then = sealed
    return cipher, verifier, then, code


def _place(settings: Settings, state: str | None, nonce: str | None) -> str:
    """Where to start again, by the sealed return page when the state is good."""
    try:
        sealed = _sealed(TokenCipher(settings), state, nonce) if nonce is not None else None
    except TokenStoreError:
        sealed = None
    return "Settings or the setup page" if sealed is None else _PLACE[sealed[1]]


def _sealed(cipher: TokenCipher, state: str | None, nonce: str) -> tuple[str, ReturnPage] | None:
    if not state:
        return None
    try:
        sealed = json.loads(cipher.decrypt(state.encode(), ttl=STATE_SECONDS))
    except (TokenStoreError, ValueError):
        return None
    if not isinstance(sealed, dict):
        return None
    expected, verifier = sealed.get("nonce"), sealed.get("verifier")
    if not isinstance(expected, str) or not isinstance(verifier, str):
        return None
    if not hmac.compare_digest(expected.encode(), nonce.encode()):
        return None
    # A state sealed before the wizard existed has no return page.
    then: ReturnPage = "onboarding" if sealed.get("then") == "onboarding" else "settings"
    return verifier, then
