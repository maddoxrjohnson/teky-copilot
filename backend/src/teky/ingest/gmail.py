import asyncio
import base64
import html
import json
import os
import random
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from email.message import EmailMessage
from typing import Any, Protocol

import structlog
from google.auth.exceptions import RefreshError
from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import Flow, InstalledAppFlow
from googleapiclient.discovery import build
from googleapiclient.errors import HttpError
from oauthlib.oauth2 import OAuth2Error
from requests import RequestException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from teky.config import Settings
from teky.db.models import OAuthCredential
from teky.ingest.message import MailMessage, parse_rfc822
from teky.ingest.tokens import TokenCipher, load_token, save_token

log = structlog.get_logger()

PROVIDER = "gmail"
READ_SCOPE = "https://www.googleapis.com/auth/gmail.readonly"
SEND_SCOPE = "https://www.googleapis.com/auth/gmail.send"
# readonly reads alerts and outreach threads; send is for notifications and approved outreach.
SCOPES = (READ_SCOPE, SEND_SCOPE)
# What reply tracking reads of each message in a thread; bodies are never fetched.
THREAD_HEADERS = (
    "From",
    "Subject",
    "Message-ID",
    "Auto-Submitted",
    "X-Autoreply",
    "X-Autorespond",
    "Precedence",
    "Content-Type",
    "X-Failed-Recipients",
)


READ_RETRIES = 6
# Gmail's quota is per user per minute and counted in units (messages.get is 5, send 100).
# Bursts trip it well below the nominal 15,000/min, so calls are paced far under that.
UNITS_PER_SECOND = 10.0
BURST_UNITS = 25.0
GET_UNITS = 5
LIST_UNITS = 5
THREAD_UNITS = 10
SEND_UNITS = 100
BACKOFF_SECONDS = 2.0
MAX_BACKOFF_SECONDS = 64.0
_RATE_REASONS = (b"rateLimitExceeded", b"userRateLimitExceeded")
_RETRY_STATUSES = frozenset({429, 500, 502, 503, 504})

type Sleep = Callable[[float], Awaitable[None]]


class GmailAuthError(Exception):
    pass


class GmailAccessLapsed(GmailAuthError):
    pass


class GmailNotConnected(GmailAuthError):
    pass


LAPSED = "Gmail access lapsed; reconnect Gmail from Settings in the dashboard"


class Mailbox(Protocol):
    async def list_message_ids(self, query: str) -> list[str]: ...
    async def get_message(self, message_id: str) -> MailMessage: ...


@dataclass(frozen=True, slots=True)
class SentMessage:
    id: str
    thread_id: str


@dataclass(frozen=True, slots=True)
class ThreadMessage:
    id: str
    # Header names lowercased; the first value of each.
    headers: dict[str, str]
    labels: frozenset[str]
    snippet: str = ""
    received_at: datetime | None = None

    def header(self, name: str) -> str:
        return self.headers.get(name.lower(), "")


class Pacer:
    def __init__(
        self,
        rate: float = UNITS_PER_SECOND,
        burst: float = BURST_UNITS,
        *,
        clock: Callable[[], float] = time.monotonic,
        sleep: Sleep = asyncio.sleep,
    ) -> None:
        self.rate = rate
        self.burst = burst
        self._clock = clock
        self._sleep = sleep
        self._tokens = burst
        self._at = clock()

    async def take(self, units: float) -> None:
        # A call costing more than the bucket holds (a send) waits for a full one and leaves
        # it in debt, which the calls after it pay off.
        needed = min(units, self.burst)
        while True:
            now = self._clock()
            self._tokens = min(self.burst, self._tokens + (now - self._at) * self.rate)
            self._at = now
            # The slack keeps float rounding from leaving it a hair short forever.
            if self._tokens >= needed - 1e-6:
                self._tokens -= units
                return
            await self._sleep((needed - self._tokens) / self.rate)


def retryable(exc: Exception) -> bool:
    if isinstance(exc, HttpError):
        status = exc.status_code
        if status in _RETRY_STATUSES:
            return True
        return status == 403 and any(reason in exc.content for reason in _RATE_REASONS)
    return isinstance(exc, (TimeoutError, ConnectionError))


def backoff(attempt: int) -> float:
    delay = min(MAX_BACKOFF_SECONDS, BACKOFF_SECONDS * 2.0**attempt)
    # Half fixed, half random, so a stalled worker and a manual run don't retry in lockstep.
    return delay / 2 + random.uniform(0, delay / 2)


def quote_label(label: str) -> str:
    # Gmail search reads a bare space as the end of the label name.
    return f'"{label}"' if any(ch.isspace() for ch in label) else label


def alert_query(settings: Settings) -> str:
    label = quote_label(settings.gmail_alert_label)
    return f"label:{label} newer_than:{settings.gmail_lookback_days}d"


def requested_scopes(settings: Settings) -> list[str]:
    return [READ_SCOPE] if settings.gmail_readonly else list(SCOPES)


def run_consent_flow(settings: Settings) -> Credentials:
    secrets = settings.google_client_secrets
    if not secrets.is_file():
        raise GmailAuthError(
            f"no OAuth client at {secrets}; create a Desktop app OAuth client in Google Cloud "
            "Console, download its JSON there, or point TEKY_GOOGLE_CLIENT_SECRETS at it"
        )
    flow = InstalledAppFlow.from_client_secrets_file(
        str(secrets), scopes=requested_scopes(settings)
    )
    # Google leaves out the refresh token when an app it already trusts asks again, unless the
    # consent screen is forced; without one the worker loses access within the hour.
    credentials: Credentials = flow.run_local_server(
        port=0, prompt="consent", access_type="offline"
    )
    if not credentials.refresh_token:
        raise GmailAuthError("Google sent no refresh token; run `teky auth gmail` again")
    return credentials


TOKEN_TIMEOUT_SECONDS = 30
# Google may grant fewer scopes than asked; oauthlib raises on that unless relaxed, and
# save_credentials records what was actually granted. Set once here, not per sign-in, since
# changing the environment from a worker thread races other threads reading it.
if not os.environ.get("OAUTHLIB_RELAX_TOKEN_SCOPE"):
    os.environ["OAUTHLIB_RELAX_TOKEN_SCOPE"] = "1"


def callback_url(settings: Settings) -> str:
    return settings.public_url.rstrip("/") + "/api/gmail/callback"


def web_flow(settings: Settings, *, code_verifier: str | None = None) -> Flow:
    secrets = settings.google_client_secrets
    redirect = callback_url(settings)
    create = (
        'create a "Web application" OAuth client in Google Cloud Console with the redirect URI '
        f"{redirect}, download its JSON and point TEKY_GOOGLE_CLIENT_SECRETS at it"
    )
    try:
        config = json.loads(secrets.read_text())
    except FileNotFoundError as exc:
        raise GmailAuthError(f"no OAuth client at {secrets}; {create}") from exc
    except (OSError, ValueError) as exc:
        raise GmailAuthError(f"{secrets} isn't a readable OAuth client file; {create}") from exc
    if not isinstance(config, dict) or "web" not in config:
        if isinstance(config, dict) and "installed" in config:
            raise GmailAuthError(
                f"{secrets} is a Desktop app OAuth client, which only `teky auth gmail` can use; "
                f"to connect from the dashboard, {create}"
            )
        raise GmailAuthError(f"{secrets} isn't a web OAuth client; {create}")
    web = config["web"]
    # The library checks every part but the secret, which the callback needs to finish.
    if not isinstance(web, dict) or not web.get("client_secret"):
        raise GmailAuthError(f"{secrets} is missing parts of the OAuth client; {create}")
    try:
        flow: Flow = Flow.from_client_config(
            config,
            scopes=requested_scopes(settings),
            redirect_uri=redirect,
            code_verifier=code_verifier,
        )
    except ValueError as exc:
        raise GmailAuthError(f"{secrets} is missing parts of the OAuth client; {create}") from exc
    return flow


def finish_web_flow(settings: Settings, code: str, code_verifier: str) -> Credentials:
    flow = web_flow(settings, code_verifier=code_verifier)
    try:
        # code= rather than the full callback URL, which oauthlib refuses over plain http.
        flow.fetch_token(code=code, timeout=TOKEN_TIMEOUT_SECONDS)
    except OAuth2Error as exc:
        raise GmailAuthError(f"Google refused the sign-in ({exc.error})") from exc
    except RequestException as exc:
        raise GmailAuthError(f"couldn't reach Google to finish the sign-in ({exc})") from exc
    credentials: Credentials = flow.credentials
    if not credentials.refresh_token:
        raise GmailAuthError("Google sent no refresh token")
    return credentials


async def save_credentials(
    session: AsyncSession, cipher: TokenCipher, credentials: Credentials, *, consented: bool = True
) -> None:
    # The consent screen lets the user untick a permission, so what was granted can be less than
    # what was asked for; sending checks the stored list before it tries.
    granted = credentials.granted_scopes
    if isinstance(granted, str):
        granted = granted.split()
    scopes = granted or credentials.scopes or SCOPES
    token: str = credentials.to_json()  # type: ignore[no-untyped-call]
    await save_token(session, cipher, PROVIDER, token, scopes, consented=consented)


async def load_credentials(session: AsyncSession, cipher: TokenCipher) -> Credentials:
    token = await load_token(session, cipher, PROVIDER)
    if token is None:
        raise GmailNotConnected(
            "Gmail isn't connected yet; connect it from Settings in the dashboard"
        )
    row = (
        await session.execute(
            select(OAuthCredential.scopes, OAuthCredential.expired_at).where(
                OAuthCredential.provider == PROVIDER
            )
        )
    ).one()
    granted, expired_at = row
    if expired_at is not None:
        # Google would only refuse again; no point spending a request to hear it.
        raise GmailAccessLapsed(LAPSED)
    try:
        # The granted scopes, so saving a refreshed token keeps them rather than claiming all.
        credentials: Credentials = Credentials.from_authorized_user_info(  # type: ignore[no-untyped-call]
            json.loads(token), list(granted or SCOPES)
        )
    except ValueError as exc:
        raise GmailAuthError(
            f"the stored Gmail token is unusable ({exc}); connect Gmail again in Settings "
            "(or run `teky auth gmail`)"
        ) from exc
    return credentials


class GmailClient:
    def __init__(
        self,
        credentials: Credentials,
        *,
        service: Any | None = None,
        pacer: Pacer | None = None,
        sleep: Sleep = asyncio.sleep,
        read_only: bool = False,
    ) -> None:
        self.credentials = credentials
        self.read_only = read_only
        self._pacer = pacer or Pacer(sleep=sleep)
        self._sleep = sleep
        self._issued_token = credentials.token
        # Set when Google refuses the refresh token, which only a new consent fixes.
        self.lapsed = False
        self._service = service or build(
            "gmail", "v1", credentials=credentials, cache_discovery=False
        )
        # httplib2 connections aren't thread-safe, so calls run one at a time off the loop.
        self._lock = asyncio.Lock()

    @property
    def refreshed(self) -> bool:
        return self.credentials.token != self._issued_token

    async def list_message_ids(self, query: str) -> list[str]:
        ids: list[str] = []
        page: str | None = None
        while True:
            request = (
                self._service.users()
                .messages()
                .list(userId="me", q=query, pageToken=page, maxResults=100)
            )
            response = await self._execute(request, units=LIST_UNITS)
            ids.extend(item["id"] for item in response.get("messages", []))
            page = response.get("nextPageToken")
            if not page:
                return ids

    async def get_message(self, message_id: str) -> MailMessage:
        request = self._service.users().messages().get(userId="me", id=message_id, format="raw")
        response = await self._execute(request, units=GET_UNITS)
        received = None
        if "internalDate" in response:
            received = datetime.fromtimestamp(int(response["internalDate"]) / 1000, UTC)
        raw = base64.urlsafe_b64decode(response["raw"] + "=" * (-len(response["raw"]) % 4))
        return parse_rfc822(raw, gmail_id=message_id, received_at=received)

    async def send(self, message: EmailMessage, *, thread_id: str | None = None) -> SentMessage:
        # Checked here and not only by scope: a token granted send before the setting was on
        # would still be allowed to.
        if self.read_only:
            raise GmailAuthError("Gmail is read-only here (TEKY_GMAIL_READONLY); nothing is sent")
        body = {"raw": base64.urlsafe_b64encode(message.as_bytes()).decode()}
        if thread_id:
            body["threadId"] = thread_id
        request = self._service.users().messages().send(userId="me", body=body)
        # Never retried: a 500 after Gmail already delivered it would send it twice.
        response = await self._execute(request, units=SEND_UNITS, retries=0)
        return SentMessage(id=str(response["id"]), thread_id=str(response.get("threadId", "")))

    async def get_thread(self, thread_id: str) -> list[ThreadMessage]:
        request = (
            self._service.users()
            .threads()
            .get(userId="me", id=thread_id, format="metadata", metadataHeaders=THREAD_HEADERS)
        )
        response = await self._execute(request, units=THREAD_UNITS)
        return [_thread_message(item) for item in response.get("messages", [])]

    async def _execute(
        self, request: Any, *, units: int, retries: int = READ_RETRIES
    ) -> dict[str, Any]:
        # googleapiclient's own retries wait seconds at most; a per-minute quota needs longer,
        # so they're off and the waiting happens here.
        async with self._lock:
            attempt = 0
            while True:
                await self._pacer.take(units)
                try:
                    response: dict[str, Any] = await asyncio.to_thread(
                        request.execute, num_retries=0
                    )
                except RefreshError as exc:
                    # invalid_grant: revoked, or past the seven days an app in Testing gets.
                    if getattr(exc, "retryable", False):
                        raise
                    self.lapsed = True
                    raise GmailAccessLapsed(LAPSED) from exc
                except Exception as exc:
                    if attempt >= retries or not retryable(exc):
                        raise
                    delay = backoff(attempt)
                    log.warning(
                        "gmail.retrying",
                        error=str(exc)[:200],
                        attempt=attempt + 1,
                        delay=round(delay, 1),
                    )
                    await self._sleep(delay)
                    attempt += 1
                    continue
                return response


def _thread_message(item: dict[str, Any]) -> ThreadMessage:
    headers: dict[str, str] = {}
    for header in item.get("payload", {}).get("headers", []):
        headers.setdefault(header["name"].lower(), header["value"])
    received = None
    if "internalDate" in item:
        received = datetime.fromtimestamp(int(item["internalDate"]) / 1000, UTC)
    return ThreadMessage(
        id=str(item["id"]),
        headers=headers,
        labels=frozenset(item.get("labelIds", [])),
        # Gmail sends snippets HTML-escaped ("I&#39;d"), even for plain-text mail.
        snippet=html.unescape(item.get("snippet", "")),
        received_at=received,
    )
