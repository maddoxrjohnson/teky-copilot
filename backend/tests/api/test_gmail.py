import json
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
import requests
from pydantic import SecretStr
from requests_oauthlib import OAuth2Session
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from teky.config import Settings
from teky.db.models import OAuthCredential
from teky.ingest.gmail import PROVIDER, SCOPES, load_credentials
from teky.ingest.tokens import TokenCipher, _fernet, mark_expired, save_token
from tests.clients import client_with

COOKIE = "teky_gmail_oauth"
KEY = "a long enough test key"


def client_file(tmp_path: Path, kind: str = "web") -> Path:
    path = tmp_path / f"{kind}.json"
    path.write_text(
        json.dumps(
            {
                kind: {
                    "client_id": "client.apps.example",
                    "client_secret": "secret",
                    "auth_uri": "https://accounts.google.com/o/oauth2/auth",
                    "token_uri": "https://oauth2.googleapis.com/token",
                }
            }
        )
    )
    return path


@pytest.fixture
def api_settings(settings: Settings, tmp_path: Path) -> Settings:
    return settings.model_copy(
        update={
            "secret_key": SecretStr(KEY),
            "google_client_secrets": client_file(tmp_path),
            "public_url": "http://localhost:8000",
            "web_origin": "http://localhost:3000",
        }
    )


class Google:
    """Stands in for Google's token endpoint."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.body: dict[str, Any] = {
            "access_token": "access",
            "refresh_token": "refresh",
            "expires_in": 3599,
            "token_type": "Bearer",
            "scope": " ".join(SCOPES),
        }
        self.status = 200
        self.sent: list[dict[str, Any]] = []
        self.timeouts: list[Any] = []
        monkeypatch.setattr(OAuth2Session, "request", self.request)

    def request(self, method: str, url: str, **kwargs: Any) -> requests.Response:
        self.sent.append(kwargs.get("data") or {})
        self.timeouts.append(kwargs.get("timeout"))
        resp = requests.Response()
        resp.status_code = self.status
        resp._content = json.dumps(self.body).encode()
        resp.headers["Content-Type"] = "application/json"
        resp.url = url
        resp.request = requests.Request(method, url).prepare()
        return resp


@pytest.fixture
def google(monkeypatch: pytest.MonkeyPatch) -> Google:
    return Google(monkeypatch)


async def connect(client: httpx.AsyncClient) -> tuple[str, str]:
    resp = await client.get("/api/gmail/connect")
    assert resp.status_code == 302
    query = parse_qs(urlsplit(resp.headers["location"]).query)
    return query["state"][0], resp.cookies[COOKIE]


async def callback(
    client: httpx.AsyncClient, state: str, nonce: str | None, **params: str
) -> httpx.Response:
    client.cookies.clear()
    headers = {"Cookie": f"{COOKIE}={nonce}"} if nonce is not None else {}
    return await client.get(
        "/api/gmail/callback",
        params={"code": "the-code", "state": state, **params},
        headers=headers,
    )


async def saved(db: AsyncSession) -> OAuthCredential | None:
    return await db.scalar(select(OAuthCredential).where(OAuthCredential.provider == PROVIDER))


@pytest.mark.db
async def test_connect_sends_the_browser_to_google(
    client: httpx.AsyncClient, api_settings: Settings
) -> None:
    resp = await client.get("/api/gmail/connect")

    assert resp.status_code == 302
    url = urlsplit(resp.headers["location"])
    assert (url.scheme, url.netloc) == ("https", "accounts.google.com")
    query = parse_qs(url.query)
    assert query["redirect_uri"] == ["http://localhost:8000/api/gmail/callback"]
    assert query["access_type"] == ["offline"]
    assert query["prompt"] == ["consent"]
    assert query["code_challenge_method"] == ["S256"]
    assert set(query["scope"][0].split()) == set(SCOPES)

    state = json.loads(TokenCipher(api_settings).decrypt(query["state"][0].encode()))
    assert state["nonce"] == resp.cookies[COOKIE]
    assert len(state["verifier"]) >= 43

    cookie = resp.headers["set-cookie"].lower()
    assert "httponly" in cookie
    assert "samesite=lax" in cookie
    assert "path=/api/gmail" in cookie
    assert "max-age=600" in cookie
    assert "secure" not in cookie


@pytest.mark.db
async def test_the_cookie_is_secure_behind_https(
    settings: Settings, tmp_path: Path, db: AsyncSession
) -> None:
    hosted = settings.model_copy(
        update={
            "secret_key": SecretStr(KEY),
            "google_client_secrets": client_file(tmp_path),
            "public_url": "https://teky.example.com/",
        }
    )
    async with client_with(hosted) as c:
        resp = await c.get("/api/gmail/connect")
    assert "secure" in resp.headers["set-cookie"].lower()
    query = parse_qs(urlsplit(resp.headers["location"]).query)
    assert query["redirect_uri"] == ["https://teky.example.com/api/gmail/callback"]


@pytest.mark.db
async def test_callback_saves_the_token_and_returns_to_settings(
    client: httpx.AsyncClient, db: AsyncSession, api_settings: Settings, google: Google
) -> None:
    state, nonce = await connect(client)
    verifier = json.loads(TokenCipher(api_settings).decrypt(state.encode()))["verifier"]

    # A top-level navigation back from Google carries no Origin header.
    resp = await callback(client, state, nonce)

    assert resp.status_code == 302
    assert resp.headers["location"] == "http://localhost:3000/settings?gmail=connected"
    assert 'teky_gmail_oauth=""' in resp.headers["set-cookie"]
    assert google.sent[0]["code"] == "the-code"
    assert google.sent[0]["code_verifier"] == verifier
    assert google.sent[0]["redirect_uri"] == "http://localhost:8000/api/gmail/callback"
    credentials = await load_credentials(db, TokenCipher(api_settings))
    assert credentials.refresh_token == "refresh"


@pytest.mark.db
async def test_callback_returns_to_the_setup_wizard_when_it_started_there(
    client: httpx.AsyncClient, api_settings: Settings, google: Google
) -> None:
    resp = await client.get("/api/gmail/connect", params={"then": "onboarding"})
    query = parse_qs(urlsplit(resp.headers["location"]).query)
    state, nonce = query["state"][0], resp.cookies[COOKIE]
    assert json.loads(TokenCipher(api_settings).decrypt(state.encode()))["then"] == "onboarding"

    resp = await callback(client, state, nonce)

    assert resp.status_code == 302
    assert resp.headers["location"] == "http://localhost:3000/onboarding?gmail=connected"


@pytest.mark.db
async def test_callback_ignores_a_return_page_that_was_not_sealed(
    client: httpx.AsyncClient, google: Google
) -> None:
    state, nonce = await connect(client)

    resp = await callback(client, state, nonce, then="onboarding")

    assert resp.headers["location"] == "http://localhost:3000/settings?gmail=connected"


@pytest.mark.db
async def test_a_state_from_before_return_pages_goes_to_settings(
    client: httpx.AsyncClient, api_settings: Settings, google: Google
) -> None:
    _, nonce = await connect(client)
    old = json.dumps({"nonce": nonce, "verifier": "v" * 43})
    state = TokenCipher(api_settings).encrypt(old).decode()

    resp = await callback(client, state, nonce)

    assert resp.headers["location"] == "http://localhost:3000/settings?gmail=connected"


@pytest.mark.db
async def test_connect_refuses_an_unknown_return_page(client: httpx.AsyncClient) -> None:
    resp = await client.get("/api/gmail/connect", params={"then": "https://evil.example"})

    assert resp.status_code == 422


@pytest.mark.db
async def test_callback_keeps_fewer_scopes_than_asked(
    client: httpx.AsyncClient,
    db: AsyncSession,
    google: Google,
) -> None:
    google.body["scope"] = SCOPES[0]
    state, nonce = await connect(client)

    resp = await callback(client, state, nonce)

    assert resp.status_code == 302, resp.text
    row = await saved(db)
    assert row is not None
    assert row.scopes == [SCOPES[0]]


@pytest.mark.db
async def test_reconnecting_clears_a_lapsed_token(
    client: httpx.AsyncClient, db: AsyncSession, api_settings: Settings, google: Google
) -> None:
    await save_token(db, TokenCipher(api_settings), PROVIDER, '{"token": "old"}', SCOPES)
    long_ago = datetime.now(UTC) - timedelta(days=9)
    await db.execute(update(OAuthCredential).values(connected_at=long_ago))
    await mark_expired(db, PROVIDER)
    state, nonce = await connect(client)

    resp = await callback(client, state, nonce)

    assert resp.status_code == 302
    row = await saved(db)
    assert row is not None
    await db.refresh(row)
    assert row.expired_at is None
    assert row.connected_at > long_ago


@pytest.mark.db
@pytest.mark.parametrize("problem", ["mismatch", "no cookie", "forged", "expired"])
async def test_callback_refuses_a_state_it_did_not_start(
    client: httpx.AsyncClient,
    db: AsyncSession,
    api_settings: Settings,
    google: Google,
    problem: str,
) -> None:
    state, nonce = await connect(client)
    if problem == "mismatch":
        nonce = "someone-elses-nonce"
    elif problem == "no cookie":
        nonce = None
    elif problem == "forged":
        state = "not-an-encrypted-state"
    else:
        payload = json.dumps({"nonce": nonce, "verifier": "v" * 43}).encode()
        old = int(time.time()) - 601
        state = _fernet("TEKY_SECRET_KEY", api_settings.secret_key).encrypt_at_time(payload, old)
        state = state.decode()

    resp = await callback(client, state, nonce)

    assert resp.status_code == 400
    assert resp.headers["content-type"].startswith("text/plain")
    assert "start again from Settings or the setup page" in resp.text
    assert google.sent == []
    assert await saved(db) is None


@pytest.mark.db
async def test_callback_without_a_refresh_token_saves_nothing(
    client: httpx.AsyncClient, db: AsyncSession, google: Google
) -> None:
    del google.body["refresh_token"]
    state, nonce = await connect(client)

    resp = await callback(client, state, nonce)

    assert resp.status_code == 400
    assert resp.headers["content-type"].startswith("text/plain")
    assert "refresh token" in resp.text
    assert await saved(db) is None


@pytest.mark.db
async def test_a_refused_code_is_a_plain_error(
    client: httpx.AsyncClient, db: AsyncSession, google: Google
) -> None:
    google.status = 400
    google.body = {"error": "invalid_grant", "error_description": "Bad Request"}
    state, nonce = await connect(client)

    resp = await callback(client, state, nonce)

    assert resp.status_code == 400
    assert resp.headers["content-type"].startswith("text/plain")
    assert "invalid_grant" in resp.text
    assert await saved(db) is None


async def connect_from_the_wizard(client: httpx.AsyncClient) -> tuple[str, str]:
    resp = await client.get("/api/gmail/connect", params={"then": "onboarding"})
    query = parse_qs(urlsplit(resp.headers["location"]).query)
    return query["state"][0], resp.cookies[COOKIE]


@pytest.mark.db
@pytest.mark.parametrize(
    ("wizard", "place"), [(False, "from Settings."), (True, "from the setup page.")]
)
async def test_a_refused_code_names_where_to_start_again(
    client: httpx.AsyncClient, google: Google, wizard: bool, place: str
) -> None:
    google.status = 400
    google.body = {"error": "invalid_grant", "error_description": "Bad Request"}
    state, nonce = await (connect_from_the_wizard(client) if wizard else connect(client))

    resp = await callback(client, state, nonce)

    assert resp.text.endswith(f"start again {place}")


@pytest.mark.db
@pytest.mark.parametrize(
    ("wizard", "place"), [(False, "from Settings"), (True, "from the setup page")]
)
async def test_declining_names_where_to_connect_again(
    client: httpx.AsyncClient, google: Google, wizard: bool, place: str
) -> None:
    state, nonce = await (connect_from_the_wizard(client) if wizard else connect(client))
    client.cookies.clear()

    resp = await client.get(
        "/api/gmail/callback",
        params={"error": "access_denied", "state": state},
        headers={"Cookie": f"{COOKIE}={nonce}"},
    )

    assert f"connect again {place} when you're ready" in resp.text


@pytest.mark.db
async def test_declining_on_google_is_a_plain_message(
    client: httpx.AsyncClient, db: AsyncSession, google: Google
) -> None:
    state, nonce = await connect(client)
    client.cookies.clear()

    resp = await client.get(
        "/api/gmail/callback",
        params={"error": "access_denied", "state": state},
        headers={"Cookie": f"{COOKIE}={nonce}"},
    )

    assert resp.status_code == 400
    assert resp.headers["content-type"].startswith("text/plain")
    assert "didn't give Teky access" in resp.text
    assert google.sent == []
    assert await saved(db) is None


@pytest.mark.db
async def test_a_desktop_client_file_names_the_fix(
    client: httpx.AsyncClient, api_settings: Settings, tmp_path: Path
) -> None:
    api_settings.google_client_secrets.write_text(client_file(tmp_path, "installed").read_text())

    resp = await client.get("/api/gmail/connect")

    assert resp.status_code == 400
    assert resp.headers["content-type"].startswith("text/plain")
    assert "Web application" in resp.text
    assert "http://localhost:8000/api/gmail/callback" in resp.text
    assert "TEKY_GOOGLE_CLIENT_SECRETS" in resp.text


@pytest.mark.db
async def test_a_missing_client_file_names_the_fix(
    client: httpx.AsyncClient, api_settings: Settings
) -> None:
    api_settings.google_client_secrets.unlink()

    resp = await client.get("/api/gmail/connect")

    assert resp.status_code == 400
    assert "TEKY_GOOGLE_CLIENT_SECRETS" in resp.text


@pytest.mark.db
async def test_the_demo_refuses_to_connect(settings: Settings, tmp_path: Path) -> None:
    demo = settings.model_copy(
        update={
            "demo": True,
            "secret_key": SecretStr(KEY),
            "google_client_secrets": client_file(tmp_path),
        }
    )
    async with client_with(demo) as c:
        connect_resp = await c.get("/api/gmail/connect")
        callback_resp = await c.get("/api/gmail/callback", params={"code": "c", "state": "s"})
    for resp in (connect_resp, callback_resp):
        assert resp.status_code == 409
        assert "demo" in resp.text


@pytest.mark.db
async def test_the_token_exchange_has_a_timeout(client: httpx.AsyncClient, google: Google) -> None:
    state, nonce = await connect(client)
    await callback(client, state, nonce)
    assert google.timeouts
    assert all(t is not None for t in google.timeouts)


@pytest.mark.db
async def test_a_used_state_cannot_be_replayed(
    client: httpx.AsyncClient, db: AsyncSession, google: Google
) -> None:
    state, _ = await connect(client)
    params = {"code": "the-code", "state": state}

    first = await client.get("/api/gmail/callback", params=params)
    assert first.status_code == 302
    cleared = first.headers["set-cookie"].lower()
    assert "path=/api/gmail" in cleared
    assert "max-age=0" in cleared

    again = await client.get("/api/gmail/callback", params=params)
    assert again.status_code == 400
    assert len(google.sent) == 1


@pytest.mark.db
async def test_a_missing_cookie_names_the_address_to_use(
    client: httpx.AsyncClient, google: Google
) -> None:
    state, _ = await connect(client)
    resp = await callback(client, state, None)
    assert resp.status_code == 400
    assert "http://localhost:8000" in resp.text


@pytest.mark.db
async def test_a_state_without_a_code_is_refused(
    client: httpx.AsyncClient, db: AsyncSession, google: Google
) -> None:
    state, nonce = await connect(client)
    client.cookies.clear()
    resp = await client.get(
        "/api/gmail/callback", params={"state": state}, headers={"Cookie": f"{COOKIE}={nonce}"}
    )
    assert resp.status_code == 400
    assert google.sent == []
    assert await saved(db) is None


@pytest.mark.db
async def test_a_non_ascii_cookie_is_refused_not_a_crash(
    client: httpx.AsyncClient, db: AsyncSession, google: Google
) -> None:
    state, _ = await connect(client)
    resp = await callback(client, state, '"\\351x"')
    assert resp.status_code == 400
    assert await saved(db) is None


@pytest.mark.db
async def test_a_made_up_error_is_not_shown(client: httpx.AsyncClient) -> None:
    resp = await client.get(
        "/api/gmail/callback", params={"error": "Teky was hacked, call 555-0100"}
    )
    assert resp.status_code == 400
    assert "555-0100" not in resp.text
    assert "didn't give Teky access" in resp.text


NO_SECRET = {
    "client_id": "client.apps.example",
    "auth_uri": "https://accounts.google.com/o/oauth2/auth",
    "token_uri": "https://oauth2.googleapis.com/token",
}


@pytest.mark.db
@pytest.mark.parametrize("web", [{"client_secret": "secret"}, NO_SECRET, "not a block"])
async def test_an_incomplete_web_client_file_names_the_fix(
    settings: Settings, tmp_path: Path, db: AsyncSession, web: object
) -> None:
    broken = tmp_path / "broken.json"
    broken.write_text(json.dumps({"web": web}))
    bad = settings.model_copy(
        update={"secret_key": SecretStr(KEY), "google_client_secrets": broken}
    )
    async with client_with(bad) as c:
        resp = await c.get("/api/gmail/connect")
    assert resp.status_code == 400
    assert resp.headers["content-type"].startswith("text/plain")
    assert "Web application" in resp.text
