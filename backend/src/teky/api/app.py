import asyncio
from collections.abc import AsyncIterator, MutableMapping, Sequence
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from typing import Any

import structlog
from arq import create_pool
from arq.connections import RedisSettings
from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.middleware.trustedhost import TrustedHostMiddleware
from starlette.types import ASGIApp, Receive, Scope, Send

from teky import __version__
from teky.api.access import AccessGuard
from teky.api.errors import register_error_handlers
from teky.api.routes import api_router, health, metrics
from teky.api.security import (
    SameOrigin,
    SecurityHeaders,
    extension_origins,
    is_extension_route,
    is_harness_route,
)
from teky.config import Settings, get_settings
from teky.db.session import create_engine, create_sessionmaker
from teky.http import create_http_client
from teky.llm import LLM
from teky.llm.factory import create_llm
from teky.logging import configure_logging
from teky.observability.metrics import MetricsMiddleware
from teky.observability.tracing import configure_tracing, instrument_engine
from teky.queue import JobQueue
from teky.services.busy import mark_web_active
from teky.services.copilot import VERSION_HEADER

_WRITES = frozenset({"POST", "PUT", "PATCH", "DELETE"})

log = structlog.get_logger()

# Always accepted, plus TEKY_ALLOWED_HOSTS behind a public hostname; any other Host is a
# DNS-rebinding page.
LOCAL_HOSTS = ["localhost", "127.0.0.1", "[::1]"]


def _cors(
    app: ASGIApp,
    origin: str,
    origin_regex: str | None = None,
    expose: Sequence[str] = (),
    headers: Sequence[str] = (),
) -> CORSMiddleware:
    return CORSMiddleware(
        app,
        allow_origins=[origin],
        allow_origin_regex=origin_regex,
        # Nothing authenticates with cookies: the dashboard is local and the extension sends a
        # bearer token, so credentialed requests stay off.
        allow_credentials=False,
        allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE"],
        allow_headers=["Authorization", "Content-Type", *headers],
        expose_headers=expose,
    )


class SplitCORS:
    """Dashboard CORS everywhere, and extension origins too on the extension's own endpoints.

    CORS only stops browsers reading responses; SameOrigin refuses the requests themselves,
    since an extension with localhost host permissions isn't bound by CORS.
    """

    def __init__(self, app: ASGIApp, settings: Settings) -> None:
        self.dashboard = _cors(app, settings.web_origin)
        self.extension = _cors(
            app,
            settings.web_origin,
            extension_origins(settings.copilot_extension_ids),
            expose=["Content-Disposition"],
            # Cloudflare Access hands the preflight to us, and the extension's real requests
            # carry its service token so Access lets them through.
            headers=["CF-Access-Client-Id", "CF-Access-Client-Secret", VERSION_HEADER],
        )

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        cors = self.extension if is_extension_route(scope.get("path", "")) else self.dashboard
        await cors(scope, receive, send)


class DashboardActivity:
    """Notes when the person last changed something from the dashboard, so `teky busy` holds a
    deploy off while they're partway through editing.

    The extension and the practice harness only reach their own routes, so any other write
    that got past the guards came from the dashboard.
    """

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        await self.app(scope, receive, send)
        path: str = scope.get("path", "")
        if (
            scope["type"] != "http"
            or scope["method"] not in _WRITES
            or not path.startswith("/api/")
            or is_extension_route(path)
            or is_harness_route(path)
        ):
            return
        redis = getattr(scope["app"].state, "redis", None)
        if redis is None:
            return
        # The response has gone out by now; a slow or missing Redis only costs this note.
        try:
            await asyncio.wait_for(mark_web_active(redis, datetime.now(UTC)), timeout=1)
        except Exception as exc:
            log.warning("web_activity_unrecorded", error=repr(exc))


def _untraced(scope: MutableMapping[str, Any]) -> bool:
    return scope.get("path") in ("/health", "/metrics")


def create_app(
    settings: Settings | None = None, *, queue: JobQueue | None = None, llm: LLM | None = None
) -> FastAPI:
    settings = settings or get_settings()
    configure_logging(settings.log_level, settings.log_json)
    tracing = configure_tracing(settings, "teky-api")

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        engine = create_engine(str(settings.database_url))
        instrument_engine(engine, tracing)
        app.state.sessionmaker = create_sessionmaker(engine)
        # For the few routes that look something up on the web, like finding a company's board.
        app.state.http = create_http_client(settings)
        if queue is not None:
            app.state.queue = queue
            yield
        else:
            pool = await create_pool(RedisSettings.from_dsn(str(settings.redis_url)))
            app.state.queue = pool
            app.state.redis = pool
            yield
            await pool.aclose()
        await app.state.http.aclose()
        await engine.dispose()

    app = FastAPI(
        title="Teky",
        version=__version__,
        lifespan=lifespan,
        # FastAPI's own spans. Its error logs are off since they would carry request bodies.
        telemetry={
            "tracing": tracing is not None,
            "tracer_provider": tracing,
            "metrics": False,
            "logs": False,
            "exclude": _untraced,
        },
    )
    app.state.settings = settings
    app.state.llm = llm or create_llm(settings)
    app.add_middleware(DashboardActivity)
    app.add_middleware(
        SameOrigin,
        web_origin=settings.web_origin,
        extension_ids=settings.copilot_extension_ids,
    )
    app.add_middleware(SplitCORS, settings=settings)
    if settings.access_team_domain:
        app.add_middleware(
            AccessGuard,
            team_domain=settings.access_team_domain,
            audiences=settings.access_audiences,
            client_id=settings.access_client_id,
            harness_client_id=settings.access_harness_client_id,
        )
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=LOCAL_HOSTS + settings.allowed_hosts)
    app.add_middleware(SecurityHeaders, web_origin=settings.web_origin)
    app.add_middleware(MetricsMiddleware)
    register_error_handlers(app)
    app.include_router(health.router)
    app.include_router(metrics.router)
    app.include_router(api_router)
    return app
