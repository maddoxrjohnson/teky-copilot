import base64
import json
from datetime import UTC, datetime, timedelta
from email.message import EmailMessage
from pathlib import Path
from typing import Any, ClassVar

import pytest
import structlog
import structlog.testing
from google.auth.exceptions import RefreshError
from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import InstalledAppFlow
from googleapiclient.errors import HttpError
from pydantic import SecretStr
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from teky.config import Settings
from teky.db.models import OAuthCredential
from teky.ingest.gmail import (
    PROVIDER,
    READ_RETRIES,
    SCOPES,
    GmailAccessLapsed,
    GmailAuthError,
    GmailClient,
    Pacer,
    alert_query,
    load_credentials,
    run_consent_flow,
    save_credentials,
    web_flow,
)
from teky.ingest.message import parse_rfc822
from teky.ingest.service import open_gmail
from teky.ingest.tokens import TokenCipher, save_token
from tests.gmail_fakes import http_error
from tests.ingest.samples import EMAILS


class FakeRequest:
    executed: ClassVar[list[int]] = []

    def __init__(self, response: dict[str, Any]) -> None:
        self.response = response

    def execute(self, num_retries: int = 0) -> dict[str, Any]:
        FakeRequest.executed.append(num_retries)
        return self.response


class FakeMessages:
    def __init__(self, pages: list[dict[str, Any]], raw: dict[str, dict[str, Any]]) -> None:
        self.pages = pages
        self.raw = raw
        self.list_calls: list[dict[str, Any]] = []

    def list(self, **kwargs: Any) -> FakeRequest:
        self.list_calls.append(kwargs)
        return FakeRequest(self.pages[len(self.list_calls) - 1])

    def get(self, *, userId: str, id: str, format: str) -> FakeRequest:
        assert (userId, format) == ("me", "raw")
        return FakeRequest(self.raw[id])


class FakeService:
    def __init__(self, messages: FakeMessages) -> None:
        self._messages = messages

    def users(self) -> "FakeService":
        return self

    def messages(self) -> FakeMessages:
        return self._messages


def credentials(token: str = "access") -> Credentials:
    return Credentials(  # type: ignore[no-untyped-call]
        token=token,
        refresh_token="refresh",
        client_id="client",
        client_secret="secret",
        token_uri="https://oauth2.googleapis.com/token",
        scopes=list(SCOPES),
    )


def test_alert_query_uses_label_and_lookback(settings: Settings) -> None:
    assert alert_query(settings) == "label:teky-alerts newer_than:14d"
    spaced = settings.model_copy(update={"gmail_alert_label": "job alerts"})
    assert alert_query(spaced) == 'label:"job alerts" newer_than:14d'


async def test_lists_every_page_of_message_ids() -> None:
    messages = FakeMessages(
        [
            {"messages": [{"id": "a"}, {"id": "b"}], "nextPageToken": "p2"},
            {"messages": [{"id": "c"}]},
        ],
        {},
    )
    client = GmailClient(credentials(), service=FakeService(messages))
    assert await client.list_message_ids("label:x") == ["a", "b", "c"]
    assert [call["pageToken"] for call in messages.list_calls] == [None, "p2"]
    assert messages.list_calls[0]["q"] == "label:x"


async def test_get_message_decodes_raw_rfc822() -> None:
    raw = (EMAILS / "linkedin.synthetic.eml").read_bytes()
    encoded = base64.urlsafe_b64encode(raw).decode().rstrip("=")
    messages = FakeMessages([], {"m1": {"raw": encoded, "internalDate": "1792418531000"}})
    client = GmailClient(credentials(), service=FakeService(messages))

    message = await client.get_message("m1")

    assert message.gmail_id == "m1"
    assert message.sender == "jobalerts-noreply@linkedin.com"
    assert message.sender_name == "LinkedIn Job Alerts"
    assert message.subject.startswith('"software engineer": Northwind Robotics')
    assert message.date == datetime(2026, 10, 19, 14, 2, 11, tzinfo=UTC)
    assert message.html is not None
    assert "Senior Backend Engineer" in message.html
    assert message.text is not None
    assert message.text.startswith("Your job alert")


def test_refreshed_notices_a_new_access_token() -> None:
    creds = credentials()
    client = GmailClient(creds, service=FakeService(FakeMessages([], {})))
    assert not client.refreshed
    creds.token = "rotated"
    assert client.refreshed


def test_message_date_falls_back_to_gmail_receipt_time() -> None:
    received = datetime(2026, 10, 20, 7, tzinfo=UTC)
    raw = b"From: alerts@hiring.cafe\r\nSubject: Jobs\r\n\r\nhello\r\n"
    message = parse_rfc822(raw, gmail_id="x", received_at=received)
    assert (message.date, message.text, message.html) == (received, "hello\r\n", None)


class FakeFlow:
    def __init__(self, granted: Credentials) -> None:
        self.granted = granted
        self.kwargs: dict[str, Any] = {}

    def run_local_server(self, **kwargs: Any) -> Credentials:
        self.kwargs = kwargs
        return self.granted


def test_consent_is_forced_so_google_sends_a_refresh_token(
    monkeypatch: pytest.MonkeyPatch, settings: Settings, tmp_path: Path
) -> None:
    secrets = tmp_path / "client.json"
    secrets.write_text("{}")
    flow = FakeFlow(credentials())
    monkeypatch.setattr(InstalledAppFlow, "from_client_secrets_file", lambda *a, **k: flow)

    run_consent_flow(settings.model_copy(update={"google_client_secrets": secrets}))
    assert flow.kwargs["prompt"] == "consent"

    flow.granted = Credentials(token="access")  # type: ignore[no-untyped-call]
    with pytest.raises(GmailAuthError, match="no refresh token"):
        run_consent_flow(settings.model_copy(update={"google_client_secrets": secrets}))


def test_read_only_mode_asks_google_only_to_read(
    monkeypatch: pytest.MonkeyPatch, settings: Settings, tmp_path: Path
) -> None:
    secrets = tmp_path / "client.json"
    secrets.write_text("{}")
    asked: list[list[str]] = []

    def installed(_path: str, scopes: list[str]) -> FakeFlow:
        asked.append(scopes)
        return FakeFlow(credentials())

    monkeypatch.setattr(InstalledAppFlow, "from_client_secrets_file", installed)
    readonly = settings.model_copy(
        update={"google_client_secrets": secrets, "gmail_readonly": True}
    )
    run_consent_flow(readonly)
    run_consent_flow(readonly.model_copy(update={"gmail_readonly": False}))
    assert asked == [[SCOPES[0]], list(SCOPES)]

    web = tmp_path / "web.json"
    client = {
        "client_id": "id",
        "client_secret": "s",
        "auth_uri": "https://a",
        "token_uri": "https://t",
    }
    web.write_text(json.dumps({"web": client}))
    flow = web_flow(readonly.model_copy(update={"google_client_secrets": web}))
    assert flow.oauth2session.scope == [SCOPES[0]]


@pytest.mark.db
async def test_a_stored_token_without_a_refresh_token_asks_for_consent(
    db: AsyncSession, settings: Settings
) -> None:
    cipher = TokenCipher(
        settings.model_copy(update={"secret_key": SecretStr("a long enough test key")})
    )
    await save_token(db, cipher, PROVIDER, '{"token": "access"}', SCOPES)

    with pytest.raises(GmailAuthError, match="connect Gmail again in Settings"):
        await load_credentials(db, cipher)


@pytest.mark.db
async def test_a_refreshed_token_is_saved_for_the_next_run(
    committed: async_sessionmaker[AsyncSession],
    settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    keyed = settings.model_copy(update={"secret_key": SecretStr("a long enough test key")})
    cipher = TokenCipher(keyed)
    async with committed() as session, session.begin():
        await save_credentials(session, cipher, credentials("stale"))
    service = FakeService(FakeMessages([], {}))
    monkeypatch.setattr(
        "teky.ingest.service.GmailClient",
        lambda creds, **kw: GmailClient(creds, service=service, **kw),
    )

    async with open_gmail(committed, keyed) as gmail:
        # What google-auth does in place when it refreshes an expired token.
        gmail.credentials.token = "fresh"

    async with committed() as session:
        loaded = await load_credentials(session, cipher)
    assert (loaded.token, loaded.refresh_token) == ("fresh", "refresh")


@pytest.mark.db
async def test_read_only_mode_never_sends_whatever_the_token_allows(
    committed: async_sessionmaker[AsyncSession],
    settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    keyed = settings.model_copy(
        update={"secret_key": SecretStr("a long enough test key"), "gmail_readonly": True}
    )
    async with committed() as session, session.begin():
        await save_credentials(session, TokenCipher(keyed), credentials("access"))
    service = ThreadService()
    monkeypatch.setattr(
        "teky.ingest.service.GmailClient",
        lambda creds, **kw: GmailClient(creds, service=service, **kw),
    )

    async with open_gmail(committed, keyed) as gmail:
        with pytest.raises(GmailAuthError, match="read-only"):
            await gmail.send(EmailMessage())
    assert service.fake.sent == []


@pytest.mark.db
async def test_only_the_granted_scopes_are_stored_and_kept_across_a_refresh(
    db: AsyncSession, settings: Settings
) -> None:
    cipher = TokenCipher(
        settings.model_copy(update={"secret_key": SecretStr("a long enough test key")})
    )
    readonly = SCOPES[0]
    granted = Credentials(  # type: ignore[no-untyped-call]
        token="access",
        refresh_token="refresh",
        client_id="client",
        client_secret="secret",
        token_uri="https://oauth2.googleapis.com/token",
        scopes=list(SCOPES),
        granted_scopes=[readonly],
    )
    await save_credentials(db, cipher, granted)

    loaded = await load_credentials(db, cipher)
    assert loaded.scopes == [readonly]
    await save_credentials(db, cipher, loaded)
    stored = await db.scalar(select(OAuthCredential.scopes))
    assert stored == [readonly]


class FakeThreads:
    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []
        self.sent: list[dict[str, Any]] = []

    def get(self, **kwargs: Any) -> FakeRequest:
        self.calls.append(kwargs)
        header = [{"name": "From", "value": "Ada <ada@acme.dev>"}]
        header.append({"name": "Message-ID", "value": "<m1@mail.gmail.com>"})
        message = {
            "id": "m1",
            "labelIds": ["INBOX"],
            "snippet": "Sure, let&#39;s talk &amp; plan",
            "internalDate": "1792000000000",
            "payload": {"headers": header},
        }
        return FakeRequest({"messages": [message]})

    def send(self, *, userId: str, body: dict[str, Any]) -> FakeRequest:
        self.sent.append(body)
        return FakeRequest({"id": "m2", "threadId": body.get("threadId", "t-new")})


class ThreadService:
    def __init__(self) -> None:
        self.fake = FakeThreads()

    def users(self) -> "ThreadService":
        return self

    def threads(self) -> FakeThreads:
        return self.fake

    def messages(self) -> FakeThreads:
        return self.fake


async def test_threads_are_read_as_headers_only() -> None:
    service = ThreadService()
    client = GmailClient(credentials(), service=service)

    [message] = await client.get_thread("t1")

    [call] = service.fake.calls
    assert (call["id"], call["format"]) == ("t1", "metadata")
    assert "Auto-Submitted" in call["metadataHeaders"]
    assert message.header("from") == "Ada <ada@acme.dev>"
    assert message.header("Message-ID") == "<m1@mail.gmail.com>"
    assert message.labels == frozenset({"INBOX"})
    assert message.received_at is not None
    # Gmail escapes snippets as HTML; Teky keeps the text itself.
    assert message.snippet == "Sure, let's talk & plan"


async def test_a_reply_is_sent_into_its_thread() -> None:
    service = ThreadService()
    client = GmailClient(credentials(), service=service, pacer=unpaced())
    email = EmailMessage()
    email["To"] = "ada@acme.dev"
    email.set_content("hi")

    sent = await client.send(email, thread_id="t1")
    fresh = await client.send(email)
    await client.get_thread("t1")

    assert (sent.id, sent.thread_id) == ("m2", "t1")
    assert fresh.thread_id == "t-new"
    assert service.fake.sent[0]["threadId"] == "t1"
    assert "threadId" not in service.fake.sent[1]


class RefusedRequest:
    def execute(self, num_retries: int = 0) -> dict[str, Any]:
        raise RefreshError("invalid_grant: Token has been expired or revoked.")


class RefusingMessages(FakeMessages):
    def list(self, **kwargs: Any) -> Any:
        return RefusedRequest()


async def test_a_refused_refresh_reads_as_lapsed_access() -> None:
    gmail = GmailClient(credentials(), service=FakeService(RefusingMessages([], {})))
    with pytest.raises(GmailAccessLapsed, match="reconnect Gmail from Settings"):
        await gmail.list_message_ids("label:x")
    assert gmail.lapsed


@pytest.mark.db
async def test_lapsed_access_is_recorded_once_and_stops_further_calls(
    committed: async_sessionmaker[AsyncSession],
    settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    keyed = settings.model_copy(update={"secret_key": SecretStr("a long enough test key")})
    cipher = TokenCipher(keyed)
    async with committed() as session, session.begin():
        await save_credentials(session, cipher, credentials())
    service = FakeService(RefusingMessages([], {}))
    monkeypatch.setattr(
        "teky.ingest.service.GmailClient",
        lambda creds, **kw: GmailClient(creds, service=service, **kw),
    )

    with structlog.testing.capture_logs() as logs:
        # An earlier test may have cached the module's logger and then reconfigured logging,
        # leaving it on a processor list capture_logs no longer sees.
        monkeypatch.setattr("teky.ingest.service.log", structlog.get_logger())
        async with open_gmail(committed, keyed) as gmail:
            # Swallowed, the way ingest carries on past one message it couldn't fetch.
            with pytest.raises(GmailAccessLapsed):
                await gmail.list_message_ids("label:x")
        with pytest.raises(GmailAccessLapsed):
            async with open_gmail(committed, keyed):
                pass
    assert [e["event"] for e in logs].count("gmail.access_lapsed") == 1

    async with committed() as session:
        assert await session.scalar(select(OAuthCredential.expired_at)) is not None
        with pytest.raises(GmailAccessLapsed):
            await load_credentials(session, cipher)

    async with committed() as session, session.begin():
        await save_credentials(session, cipher, credentials())
        assert (await load_credentials(session, cipher)).refresh_token == "refresh"


@pytest.mark.db
async def test_a_refresh_keeps_the_consent_time(
    committed: async_sessionmaker[AsyncSession],
    settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    keyed = settings.model_copy(update={"secret_key": SecretStr("a long enough test key")})
    cipher = TokenCipher(keyed)
    consented = datetime.now(UTC) - timedelta(days=3)
    async with committed() as session, session.begin():
        await save_credentials(session, cipher, credentials("stale"))
        await session.execute(update(OAuthCredential).values(connected_at=consented))
    service = FakeService(FakeMessages([], {}))
    monkeypatch.setattr(
        "teky.ingest.service.GmailClient",
        lambda creds, **kw: GmailClient(creds, service=service, **kw),
    )

    async with open_gmail(committed, keyed) as gmail:
        gmail.credentials.token = "fresh"

    async with committed() as session:
        assert await session.scalar(select(OAuthCredential.connected_at)) == consented


def unpaced() -> Pacer:
    return Pacer(rate=1e9, burst=1e9)


RATE_LIMITED = http_error(403, "rateLimitExceeded")


class FlakyRequest:
    def __init__(self, failures: list[Exception], response: dict[str, Any]) -> None:
        self.failures = failures
        self.response = response
        self.attempts = 0

    def execute(self, num_retries: int = 0) -> dict[str, Any]:
        self.attempts += 1
        if self.failures:
            raise self.failures.pop(0)
        return self.response


class FlakyMessages:
    def __init__(self, request: FlakyRequest) -> None:
        self.request = request

    def get(self, **kwargs: Any) -> FlakyRequest:
        return self.request

    def send(self, **kwargs: Any) -> FlakyRequest:
        return self.request


def flaky_client(
    failures: list[Exception], sleeps: list[float]
) -> tuple[GmailClient, FlakyRequest]:
    raw = base64.urlsafe_b64encode((EMAILS / "indeed.synthetic.eml").read_bytes()).decode()
    request = FlakyRequest(failures, {"raw": raw, "id": "m1", "threadId": "t1"})

    async def sleep(seconds: float) -> None:
        sleeps.append(seconds)

    service = FakeService(FlakyMessages(request))  # type: ignore[arg-type]
    return GmailClient(credentials(), service=service, pacer=unpaced(), sleep=sleep), request


async def test_reads_back_off_through_rate_limits() -> None:
    sleeps: list[float] = []
    failures: list[Exception] = [RATE_LIMITED, http_error(429), http_error(503), TimeoutError()]
    client, request = flaky_client(failures, sleeps)

    message = await client.get_message("m1")

    assert message.sender == "alert@indeed.com"
    assert request.attempts == 5
    # Each wait doubles, with jitter keeping it in the upper half of its step.
    assert len(sleeps) == 4
    for attempt, delay in enumerate(sleeps):
        assert 2.0 * 2**attempt / 2 <= delay <= 2.0 * 2**attempt


async def test_a_lasting_rate_limit_gives_up_after_the_retries() -> None:
    client, request = flaky_client([RATE_LIMITED] * (READ_RETRIES + 1), [])

    with pytest.raises(HttpError):
        await client.get_message("m1")
    assert request.attempts == READ_RETRIES + 1


@pytest.mark.parametrize(
    "error", [http_error(403, "insufficientPermissions"), http_error(404, "notFound")]
)
async def test_errors_that_wont_pass_are_not_retried(error: HttpError) -> None:
    client, request = flaky_client([error], [])

    with pytest.raises(HttpError):
        await client.get_message("m1")
    assert request.attempts == 1


async def test_a_send_is_never_retried() -> None:
    client, request = flaky_client([http_error(503)], [])
    email = EmailMessage()
    email.set_content("hi")

    # A 500 can come after Gmail already delivered it, and a retry would send it twice.
    with pytest.raises(HttpError):
        await client.send(email)
    assert request.attempts == 1


async def test_pacer_spends_its_burst_then_keeps_to_the_rate() -> None:
    now = [0.0]
    sleeps: list[float] = []

    async def sleep(seconds: float) -> None:
        sleeps.append(seconds)
        now[0] += seconds

    pacer = Pacer(rate=25, burst=50, clock=lambda: now[0], sleep=sleep)
    for _ in range(30):
        await pacer.take(5)

    # Ten gets ride the burst; the other twenty wait 0.2s each, so 30 gets take 4s.
    assert len(sleeps) == 20
    assert now[0] == pytest.approx(4.0)

    await pacer.take(100)
    # A send costs more than the bucket holds: it waits for a full bucket and runs into debt.
    assert now[0] == pytest.approx(6.0)
    await pacer.take(5)
    assert now[0] == pytest.approx(8.2)
