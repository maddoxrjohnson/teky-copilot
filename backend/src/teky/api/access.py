import asyncio
from time import monotonic
from typing import Any

import httpx
import jwt
import structlog
from starlette.datastructures import Headers
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Receive, Scope, Send

from teky.api.security import is_extension_route, is_harness_route

log = structlog.get_logger()

HEADER = "cf-access-jwt-assertion"
# Clocks drift a little between Cloudflare's edge and this server.
LEEWAY = 60
# An unknown key id refetches the keys at most this often, so junk tokens can't hammer Cloudflare.
REFETCH_AFTER = 60.0
# Keys are re-read this often, so a key Cloudflare retires stops working here too.
KEYS_MAX_AGE = 3600.0
# After a failed fetch, answer 503 at once for this long instead of waiting on Cloudflare again.
RETRY_AFTER_FAILURE = 5.0


class KeysUnavailable(Exception):
    pass


class Refused(Exception):
    pass


class AccessGuard:
    """Refuses requests that didn't come through Cloudflare Access.

    Access signs every request it lets through, so checking that signature here keeps the API
    closed even when an Access app is missing or set up wrong.
    """

    def __init__(
        self,
        app: ASGIApp,
        *,
        team_domain: str,
        audiences: list[str],
        client_id: str | None,
        harness_client_id: str | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self.app = app
        self.issuer = f"https://{team_domain}"
        self.certs_url = f"{self.issuer}/cdn-cgi/access/certs"
        self.audiences = audiences
        self.client_id = client_id
        self.harness_client_id = harness_client_id
        self.transport = transport
        self.keys: dict[str, Any] = {}
        self.fetched_at: float | None = None
        self.failed_at: float | None = None
        self.lock = asyncio.Lock()

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        kind = scope["type"]
        if kind not in ("http", "websocket") or self._exempt(scope):
            await self.app(scope, receive, send)
            return
        try:
            reason = await self._refuse(scope["path"], Headers(scope=scope).get(HEADER))
        except KeysUnavailable as exc:
            log.warning("access_keys_unavailable", reason=str(exc))
            if kind == "websocket":
                await send({"type": "websocket.close", "code": 1008})
                return
            body = {
                "detail": "can't check Cloudflare Access right now",
                "code": "access_unavailable",
            }
            await JSONResponse(body, 503)(scope, receive, send)
            return
        if reason:
            log.warning("access_refused", reason=reason, path=scope["path"])
            if kind == "websocket":
                await send({"type": "websocket.close", "code": 1008})
                return
            body = {"detail": "sign in through Cloudflare Access", "code": "access_required"}
            await JSONResponse(body, 403)(scope, receive, send)
            return
        await self.app(scope, receive, send)

    @staticmethod
    def _exempt(scope: Scope) -> bool:
        if scope["type"] != "http":
            return False
        if scope["path"] == "/health":
            return True
        # Access lets preflights through without a token; the CORS middleware answers them, but
        # only when they name an origin.
        headers = Headers(scope=scope)
        return (
            scope["method"] == "OPTIONS"
            and "origin" in headers
            and "access-control-request-method" in headers
        )

    async def _refuse(self, path: str, token: str | None) -> str | None:
        try:
            claims = await self._claims(token)
        except Refused as exc:
            return str(exc)
        # Access has already applied the email policy to a person.
        email = claims.get("email")
        if isinstance(email, str) and email:
            return None
        # A service token: the extension's or the harness's, each only on its own routes.
        common_name = claims.get("common_name")
        if self.client_id and common_name == self.client_id:
            allowed, whose = is_extension_route(path), "extension"
        elif self.harness_client_id and common_name == self.harness_client_id:
            allowed, whose = is_harness_route(path), "harness"
        else:
            return "unknown service token"
        return None if allowed else f"service token outside the {whose}'s routes"

    async def _claims(self, token: str | None) -> dict[str, Any]:
        if not token:
            raise Refused("no token")
        try:
            header = jwt.get_unverified_header(token)
        except jwt.PyJWTError as exc:
            raise Refused("malformed token") from exc
        kid = header.get("kid")
        if header.get("alg") != "RS256" or not isinstance(kid, str):
            raise Refused("wrong algorithm or no key id")
        key = await self._key(kid)
        if key is None:
            raise Refused("unknown key")
        try:
            return jwt.decode(
                token,
                key,
                algorithms=["RS256"],
                audience=self.audiences,
                issuer=self.issuer,
                leeway=LEEWAY,
                options={"require": ["exp", "iss", "aud"]},
            )
        except jwt.PyJWTError as exc:
            raise Refused(f"invalid token: {type(exc).__name__}") from exc

    async def _key(self, kid: str) -> Any:
        if kid in self.keys and not self._stale():
            return self.keys[kid]
        async with self.lock:
            stale = self._stale()
            if kid in self.keys and not stale:
                return self.keys[kid]
            now = monotonic()
            if self.failed_at is not None and now - self.failed_at < RETRY_AFTER_FAILURE:
                if kid in self.keys:
                    return self.keys[kid]
                raise KeysUnavailable("the last fetch failed")
            if not stale and self.fetched_at is not None and now - self.fetched_at < REFETCH_AFTER:
                return None
            try:
                self.keys = await self._fetch()
            except KeysUnavailable:
                self.failed_at = monotonic()
                # Keep serving the old keys rather than locking everyone out.
                if kid in self.keys:
                    return self.keys[kid]
                raise
            self.fetched_at = monotonic()
            self.failed_at = None
        return self.keys.get(kid)

    def _stale(self) -> bool:
        return self.fetched_at is not None and monotonic() - self.fetched_at >= KEYS_MAX_AGE

    async def _fetch(self) -> dict[str, Any]:
        try:
            async with httpx.AsyncClient(transport=self.transport, timeout=10.0) as client:
                resp = await client.get(self.certs_url)
                resp.raise_for_status()
                keys = jwt.PyJWKSet.from_dict(resp.json())
        except (httpx.HTTPError, ValueError, TypeError, AttributeError, jwt.PyJWTError) as exc:
            raise KeysUnavailable(f"{type(exc).__name__}: {exc}") from exc
        return {k.key_id: k.key for k in keys.keys if k.key_id}
