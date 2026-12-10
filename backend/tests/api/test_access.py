import json
import time
from collections.abc import Callable, Iterator
from typing import Any

import httpx
import jwt
import pytest
import respx
import structlog
from cryptography.hazmat.primitives.asymmetric import rsa
from jwt.algorithms import RSAAlgorithm
from starlette.types import Message, Receive, Scope, Send

from teky.api import access as access_module
from teky.api.access import AccessGuard
from teky.config import Settings

pytestmark = pytest.mark.db

TEAM = "myteam.cloudflareaccess.com"
CERTS = f"https://{TEAM}/cdn-cgi/access/certs"
AUD = "main-app-aud"
CLIENT_ID = "test-service-token.access"
HARNESS_ID = "test-harness-token.access"


def _key() -> rsa.RSAPrivateKey:
    return rsa.generate_private_key(public_exponent=65537, key_size=2048)


KEY = _key()
NEW_KEY = _key()
OTHER_KEY = _key()


def jwks(*keys: tuple[str, rsa.RSAPrivateKey]) -> dict[str, Any]:
    entries = []
    for kid, key in keys:
        entry = json.loads(RSAAlgorithm.to_jwk(key.public_key()))
        entries.append(entry | {"kid": kid, "alg": "RS256", "use": "sig"})
    return {"keys": entries}


def token(
    key: rsa.RSAPrivateKey = KEY,
    kid: str = "k1",
    headers: dict[str, str] | None = None,
    **claims: Any,
) -> str:
    now = int(time.time())
    body = {"aud": [AUD], "iss": f"https://{TEAM}", "iat": now, "exp": now + 600, "sub": "u1"}
    body |= {"email": "person@example.com"} | claims
    body = {k: v for k, v in body.items() if v is not None}
    return jwt.encode(body, key, algorithm="RS256", headers={"kid": kid} | (headers or {}))


def service_token(common_name: str = CLIENT_ID) -> str:
    return token(email=None, sub="", common_name=common_name)


def access(value: str) -> dict[str, str]:
    return {"Cf-Access-Jwt-Assertion": value}


@pytest.fixture
def api_settings(settings: Settings) -> Settings:
    return settings.model_copy(
        update={
            "access_team_domain": TEAM,
            "access_audiences": ["other-aud", AUD],
            "access_client_id": CLIENT_ID,
            "access_harness_client_id": HARNESS_ID,
        }
    )


@pytest.fixture
def certs() -> Iterator[respx.Route]:
    with respx.mock(assert_all_called=False) as mock:
        yield mock.get(CERTS).respond(200, json=jwks(("k1", KEY)))


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> Clock:
    clock = Clock()
    monkeypatch.setattr(access_module, "monotonic", clock)
    return clock


@pytest.fixture
def logs(monkeypatch: pytest.MonkeyPatch) -> structlog.testing.CapturingLogger:
    # Not capture_logs(): configure_logging caches the logger on first use, which hides it there.
    cap = structlog.testing.CapturingLogger()
    monkeypatch.setattr(access_module, "log", cap)
    return cap


def refusals(cap: structlog.testing.CapturingLogger) -> list[str]:
    return [e.kwargs["reason"] for e in cap.calls if e.args == ("access_refused",)]


class TestOff:
    @pytest.fixture
    def api_settings(self, settings: Settings) -> Settings:
        return settings

    async def test_no_header_is_needed(self, client: httpx.AsyncClient) -> None:
        assert (await client.get("/api/settings")).status_code == 200


class TestOn:
    async def test_a_missing_header_is_refused(
        self, client: httpx.AsyncClient, certs: respx.Route
    ) -> None:
        resp = await client.get("/api/settings")
        assert resp.status_code == 403
        assert resp.json()["code"] == "access_required"
        assert not certs.called

    @pytest.mark.parametrize(
        ("make", "reason"),
        [
            (lambda: "garbage", "malformed token"),
            (lambda: token(key=OTHER_KEY), "invalid token: InvalidSignatureError"),
            (lambda: token(aud=["someone-elses-aud"]), "invalid token: InvalidAudienceError"),
            (
                lambda: token(iss="https://otherteam.cloudflareaccess.com"),
                "invalid token: InvalidIssuerError",
            ),
            (
                lambda: token(iat=int(time.time()) - 7200, exp=int(time.time()) - 3600),
                "invalid token: ExpiredSignatureError",
            ),
            (lambda: token(exp=None), "invalid token: MissingRequiredClaimError"),
        ],
        ids=["garbage", "wrong-key", "wrong-aud", "wrong-iss", "expired", "no-exp"],
    )
    async def test_a_bad_token_is_refused(
        self,
        client: httpx.AsyncClient,
        certs: respx.Route,
        logs: structlog.testing.CapturingLogger,
        make: Callable[[], str],
        reason: str,
    ) -> None:
        resp = await client.get("/api/settings", headers=access(make()))
        assert resp.status_code == 403
        assert resp.json()["code"] == "access_required"
        assert refusals(logs) == [reason]

    async def test_an_hs256_token_is_refused(
        self, client: httpx.AsyncClient, certs: respx.Route, logs: structlog.testing.CapturingLogger
    ) -> None:
        now = int(time.time())
        claims = {"aud": [AUD], "iss": f"https://{TEAM}", "exp": now + 600, "email": "a@b.c"}
        forged = jwt.encode(
            claims, "a shared secret that is long enough for sha256", "HS256", {"kid": "k1"}
        )
        resp = await client.get("/api/settings", headers=access(forged))
        assert resp.status_code == 403
        assert refusals(logs) == ["wrong algorithm or no key id"]

    async def test_an_unsigned_token_is_refused(
        self, client: httpx.AsyncClient, certs: respx.Route, logs: structlog.testing.CapturingLogger
    ) -> None:
        now = int(time.time())
        claims = {"aud": [AUD], "iss": f"https://{TEAM}", "exp": now + 600, "email": "a@b.c"}
        forged = jwt.encode(claims, None, "none", {"kid": "k1"})
        resp = await client.get("/api/settings", headers=access(forged))
        assert resp.status_code == 403
        assert refusals(logs) == ["wrong algorithm or no key id"]

    async def test_a_person_reaches_a_dashboard_route(
        self, client: httpx.AsyncClient, certs: respx.Route
    ) -> None:
        resp = await client.get("/api/settings", headers=access(token()))
        assert resp.status_code == 200
        assert certs.call_count == 1

    async def test_the_keys_are_fetched_once(
        self, client: httpx.AsyncClient, certs: respx.Route
    ) -> None:
        for _ in range(3):
            resp = await client.get("/api/settings", headers=access(token()))
            assert resp.status_code == 200
        assert certs.call_count == 1

    async def test_health_needs_no_token(
        self, client: httpx.AsyncClient, certs: respx.Route
    ) -> None:
        assert (await client.get("/health")).status_code == 200

    @pytest.mark.parametrize("path", ["/health/", "/healthx"])
    async def test_other_health_paths_need_a_token(
        self,
        client: httpx.AsyncClient,
        certs: respx.Route,
        logs: structlog.testing.CapturingLogger,
        path: str,
    ) -> None:
        assert (await client.get(path)).status_code == 403
        assert refusals(logs) == ["no token"]

    async def test_metrics_needs_a_token(
        self, client: httpx.AsyncClient, certs: respx.Route
    ) -> None:
        assert (await client.get("/metrics")).status_code == 403
        assert (await client.get("/openapi.json")).status_code == 403

    async def test_a_preflight_needs_no_token(
        self, client: httpx.AsyncClient, api_settings: Settings, certs: respx.Route
    ) -> None:
        resp = await client.options(
            "/api/settings",
            headers={
                "Origin": api_settings.web_origin,
                "Access-Control-Request-Method": "GET",
            },
        )
        assert resp.status_code == 200
        assert resp.headers["access-control-allow-origin"] == api_settings.web_origin
        assert not certs.called

    async def test_an_options_request_that_is_not_a_preflight_needs_a_token(
        self, client: httpx.AsyncClient, certs: respx.Route, logs: structlog.testing.CapturingLogger
    ) -> None:
        resp = await client.options("/api/settings")
        assert resp.status_code == 403
        assert refusals(logs) == ["no token"]

    async def test_a_preflight_without_an_origin_needs_a_token(
        self, client: httpx.AsyncClient, certs: respx.Route, logs: structlog.testing.CapturingLogger
    ) -> None:
        # CORS only answers preflights that name an origin; anything else reaches the routes.
        resp = await client.options(
            "/api/settings", headers={"Access-Control-Request-Method": "GET"}
        )
        assert resp.status_code == 403
        assert refusals(logs) == ["no token"]

    async def test_a_websocket_without_a_token_is_closed(
        self, api_settings: Settings, certs: respx.Route, logs: structlog.testing.CapturingLogger
    ) -> None:
        async def inner(scope: Scope, receive: Receive, send: Send) -> None:
            raise AssertionError("reached the app")

        guard = AccessGuard(inner, team_domain=TEAM, audiences=[AUD], client_id=CLIENT_ID)
        sent: list[Message] = []

        async def receive() -> Message:
            return {"type": "websocket.connect"}

        async def send(message: Message) -> None:
            sent.append(message)

        await guard({"type": "websocket", "path": "/ws", "headers": []}, receive, send)
        assert sent == [{"type": "websocket.close", "code": 1008}]
        assert refusals(logs) == ["no token"]
        assert not certs.called

    @pytest.mark.parametrize("email", ["", None], ids=["empty", "null"])
    async def test_an_empty_email_is_not_a_person(
        self,
        client: httpx.AsyncClient,
        certs: respx.Route,
        logs: structlog.testing.CapturingLogger,
        email: str | None,
    ) -> None:
        value = jwt.encode(
            {
                "aud": [AUD],
                "iss": f"https://{TEAM}",
                "exp": int(time.time()) + 600,
                "email": email,
            },
            KEY,
            algorithm="RS256",
            headers={"kid": "k1"},
        )
        resp = await client.get("/api/settings", headers=access(value))
        assert resp.status_code == 403
        assert refusals(logs) == ["unknown service token"]

    async def test_the_service_token_reaches_extension_routes(
        self, client: httpx.AsyncClient, certs: respx.Route
    ) -> None:
        resp = await client.get("/api/copilot/me", headers=access(service_token()))
        # Past Access to the copilot's own check, which wants a pairing token.
        assert resp.status_code == 401

    @pytest.mark.parametrize(
        "path", ["/api/settings", "/api/copilot/pairings", "/api/copilot/waiting"]
    )
    async def test_the_service_token_cannot_reach_dashboard_routes(
        self,
        client: httpx.AsyncClient,
        certs: respx.Route,
        logs: structlog.testing.CapturingLogger,
        path: str,
    ) -> None:
        resp = await client.get(path, headers=access(service_token()))
        assert resp.status_code == 403
        assert resp.json()["code"] == "access_required"
        assert refusals(logs) == ["service token outside the extension's routes"]

    async def test_another_service_token_is_refused(
        self, client: httpx.AsyncClient, certs: respx.Route, logs: structlog.testing.CapturingLogger
    ) -> None:
        resp = await client.get("/api/copilot/me", headers=access(service_token("someone-else")))
        assert resp.status_code == 403
        assert refusals(logs) == ["unknown service token"]

    @pytest.mark.parametrize("path", ["/api/harness/answers", "/api/harness/profile-answers"])
    async def test_the_harness_token_reaches_harness_routes(
        self,
        client: httpx.AsyncClient,
        certs: respx.Route,
        logs: structlog.testing.CapturingLogger,
        path: str,
    ) -> None:
        resp = await client.get(path, headers=access(service_token(HARNESS_ID)))
        assert resp.status_code == 200
        assert refusals(logs) == []

    @pytest.mark.parametrize("path", ["/api/copilot/me", "/api/settings", "/api/harnessed"])
    async def test_the_harness_token_cannot_reach_other_routes(
        self,
        client: httpx.AsyncClient,
        certs: respx.Route,
        logs: structlog.testing.CapturingLogger,
        path: str,
    ) -> None:
        resp = await client.get(path, headers=access(service_token(HARNESS_ID)))
        assert resp.status_code == 403
        assert refusals(logs) == ["service token outside the harness's routes"]

    async def test_the_extension_token_cannot_reach_harness_routes(
        self, client: httpx.AsyncClient, certs: respx.Route, logs: structlog.testing.CapturingLogger
    ) -> None:
        resp = await client.get("/api/harness/accounts", headers=access(service_token()))
        assert resp.status_code == 403
        assert refusals(logs) == ["service token outside the extension's routes"]

    async def test_a_rotated_key_is_fetched(
        self, client: httpx.AsyncClient, certs: respx.Route, clock: Clock
    ) -> None:
        assert (await client.get("/api/settings", headers=access(token()))).status_code == 200
        clock.now += 61
        certs.respond(200, json=jwks(("k1", KEY), ("k2", NEW_KEY)))
        rotated = token(key=NEW_KEY, kid="k2")
        assert (await client.get("/api/settings", headers=access(rotated))).status_code == 200
        assert certs.call_count == 2

    async def test_unknown_keys_refetch_at_most_once_a_minute(
        self,
        client: httpx.AsyncClient,
        certs: respx.Route,
        clock: Clock,
        logs: structlog.testing.CapturingLogger,
    ) -> None:
        assert (await client.get("/api/settings", headers=access(token()))).status_code == 200
        clock.now += 61
        for kid in ("k2", "k3"):
            unknown = token(key=OTHER_KEY, kid=kid)
            assert (await client.get("/api/settings", headers=access(unknown))).status_code == 403
        assert certs.call_count == 2
        assert refusals(logs) == ["unknown key", "unknown key"]

    async def test_old_keys_are_refetched_after_an_hour(
        self, client: httpx.AsyncClient, certs: respx.Route, clock: Clock
    ) -> None:
        assert (await client.get("/api/settings", headers=access(token()))).status_code == 200
        clock.now += 3599
        assert (await client.get("/api/settings", headers=access(token()))).status_code == 200
        assert certs.call_count == 1
        clock.now += 2
        # k1 is gone from the new set, so a revoked key stops working.
        certs.respond(200, json=jwks(("k2", NEW_KEY)))
        assert (await client.get("/api/settings", headers=access(token()))).status_code == 403
        assert certs.call_count == 2

    async def test_old_keys_are_kept_when_the_refetch_fails(
        self, client: httpx.AsyncClient, certs: respx.Route, clock: Clock
    ) -> None:
        assert (await client.get("/api/settings", headers=access(token()))).status_code == 200
        clock.now += 3601
        certs.respond(500)
        assert (await client.get("/api/settings", headers=access(token()))).status_code == 200
        assert certs.call_count == 2

    @pytest.mark.parametrize(
        "failure",
        [httpx.Response(500), httpx.Response(200, text="not json"), httpx.ConnectError("down")],
        ids=["status", "json", "network"],
    )
    async def test_a_key_fetch_failure_is_unavailable(
        self, client: httpx.AsyncClient, certs: respx.Route, failure: Any
    ) -> None:
        if isinstance(failure, Exception):
            certs.side_effect = failure
        else:
            certs.return_value = failure
        resp = await client.get("/api/settings", headers=access(token()))
        assert resp.status_code == 503
        assert resp.json()["code"] == "access_unavailable"

    async def test_a_failed_fetch_is_not_retried_for_five_seconds(
        self, client: httpx.AsyncClient, certs: respx.Route, clock: Clock
    ) -> None:
        certs.respond(500)
        for _ in range(3):
            resp = await client.get("/api/settings", headers=access(token()))
            assert resp.status_code == 503
        assert certs.call_count == 1
        clock.now += 6
        certs.respond(200, json=jwks(("k1", KEY)))
        assert (await client.get("/api/settings", headers=access(token()))).status_code == 200
        assert certs.call_count == 2


class TestNoHarnessToken:
    @pytest.fixture
    def api_settings(self, settings: Settings) -> Settings:
        return settings.model_copy(
            update={
                "access_team_domain": TEAM,
                "access_audiences": [AUD],
                "access_client_id": CLIENT_ID,
            }
        )

    async def test_the_harness_token_is_refused_when_unset(
        self, client: httpx.AsyncClient, certs: respx.Route, logs: structlog.testing.CapturingLogger
    ) -> None:
        resp = await client.get("/api/harness/answers", headers=access(service_token(HARNESS_ID)))
        assert resp.status_code == 403
        assert refusals(logs) == ["unknown service token"]
