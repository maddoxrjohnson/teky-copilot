import asyncio
import base64
import json
from datetime import UTC, datetime
from email.message import EmailMessage
from typing import Any, Protocol

from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import InstalledAppFlow
from googleapiclient.discovery import build
from sqlalchemy.ext.asyncio import AsyncSession

from teky.config import Settings
from teky.ingest.message import MailMessage, parse_rfc822
from teky.ingest.tokens import TokenCipher, load_token, save_token

PROVIDER = "gmail"
# send is for notifications to the account itself.
SCOPES = (
    "https://www.googleapis.com/auth/gmail.readonly",
    "https://www.googleapis.com/auth/gmail.send",
)


class GmailAuthError(Exception):
    pass


class Mailbox(Protocol):
    async def list_message_ids(self, query: str) -> list[str]: ...
    async def get_message(self, message_id: str) -> MailMessage: ...


def alert_query(settings: Settings) -> str:
    label = settings.gmail_alert_label
    if any(ch.isspace() for ch in label):
        label = f'"{label}"'
    return f"label:{label} newer_than:{settings.gmail_lookback_days}d"


def run_consent_flow(settings: Settings) -> Credentials:
    secrets = settings.google_client_secrets
    if not secrets.is_file():
        raise GmailAuthError(
            f"no OAuth client at {secrets}; create a Desktop app OAuth client in Google Cloud "
            "Console, download its JSON there, or point TEKY_GOOGLE_CLIENT_SECRETS at it"
        )
    flow = InstalledAppFlow.from_client_secrets_file(str(secrets), scopes=list(SCOPES))
    # Google leaves out the refresh token when an app it already trusts asks again, unless the
    # consent screen is forced; without one the worker loses access within the hour.
    credentials: Credentials = flow.run_local_server(
        port=0, prompt="consent", access_type="offline"
    )
    if not credentials.refresh_token:
        raise GmailAuthError("Google sent no refresh token; run `teky auth gmail` again")
    return credentials


async def save_credentials(
    session: AsyncSession, cipher: TokenCipher, credentials: Credentials
) -> None:
    scopes = credentials.scopes or SCOPES
    token: str = credentials.to_json()  # type: ignore[no-untyped-call]
    await save_token(session, cipher, PROVIDER, token, scopes)


async def load_credentials(session: AsyncSession, cipher: TokenCipher) -> Credentials:
    token = await load_token(session, cipher, PROVIDER)
    if token is None:
        raise GmailAuthError("Gmail isn't connected yet; run `teky auth gmail`")
    try:
        credentials: Credentials = Credentials.from_authorized_user_info(  # type: ignore[no-untyped-call]
            json.loads(token), list(SCOPES)
        )
    except ValueError as exc:
        raise GmailAuthError(
            f"the stored Gmail token is unusable ({exc}); run `teky auth gmail`"
        ) from exc
    return credentials


class GmailClient:
    def __init__(self, credentials: Credentials, *, service: Any | None = None) -> None:
        self.credentials = credentials
        self._issued_token = credentials.token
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
            response = await self._execute(request)
            ids.extend(item["id"] for item in response.get("messages", []))
            page = response.get("nextPageToken")
            if not page:
                return ids

    async def get_message(self, message_id: str) -> MailMessage:
        request = self._service.users().messages().get(userId="me", id=message_id, format="raw")
        response = await self._execute(request)
        received = None
        if "internalDate" in response:
            received = datetime.fromtimestamp(int(response["internalDate"]) / 1000, UTC)
        raw = base64.urlsafe_b64decode(response["raw"] + "=" * (-len(response["raw"]) % 4))
        return parse_rfc822(raw, gmail_id=message_id, received_at=received)

    async def send(self, message: EmailMessage) -> str:
        raw = base64.urlsafe_b64encode(message.as_bytes()).decode()
        request = self._service.users().messages().send(userId="me", body={"raw": raw})
        response = await self._execute(request)
        return str(response["id"])

    async def _execute(self, request: Any) -> dict[str, Any]:
        async with self._lock:
            response: dict[str, Any] = await asyncio.to_thread(request.execute)
        return response
