import re
from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager

from arq import create_pool
from arq.connections import RedisSettings
from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.middleware.trustedhost import TrustedHostMiddleware
from starlette.types import ASGIApp, Receive, Scope, Send

from teky import __version__
from teky.api.errors import register_error_handlers
from teky.api.routes import api_router, health
from teky.config import Settings, get_settings
from teky.db.session import create_engine, create_sessionmaker
from teky.llm import LLM, AnthropicLLM
from teky.logging import configure_logging
from teky.worker.queue import JobQueue

# Teky only ever listens on this machine; any other Host is a DNS-rebinding page.
LOCAL_HOSTS = ["localhost", "127.0.0.1", "[::1]"]


def _cors(
    app: ASGIApp, origin: str, origin_regex: str | None = None, expose: Sequence[str] = ()
) -> CORSMiddleware:
    return CORSMiddleware(
        app,
        allow_origins=[origin],
        allow_origin_regex=origin_regex,
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
        expose_headers=expose,
    )


_DASHBOARD_ONLY = ("/api/copilot/pairings", "/api/copilot/waiting")


class SplitCORS:
    """Dashboard CORS everywhere, and extension origins too on the extension's own endpoints.

    CORS only stops browsers reading responses; the routes on _DASHBOARD_ONLY also check the
    Origin themselves (see routes/copilot.py), since an extension with localhost host
    permissions isn't bound by CORS.
    """

    def __init__(self, app: ASGIApp, settings: Settings) -> None:
        ids = "|".join(map(re.escape, settings.copilot_extension_ids)) or "[a-p]{32}"
        self.dashboard = _cors(app, settings.web_origin)
        self.extension = _cors(
            app,
            settings.web_origin,
            f"chrome-extension://(?:{ids})",
            expose=["Content-Disposition"],
        )

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        path: str = scope.get("path", "")
        for_extension = path.startswith("/api/copilot/") and not path.startswith(_DASHBOARD_ONLY)
        await (self.extension if for_extension else self.dashboard)(scope, receive, send)


def create_app(
    settings: Settings | None = None, *, queue: JobQueue | None = None, llm: LLM | None = None
) -> FastAPI:
    settings = settings or get_settings()
    configure_logging(settings.log_level, settings.log_json)

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        engine = create_engine(str(settings.database_url))
        app.state.sessionmaker = create_sessionmaker(engine)
        if queue is not None:
            app.state.queue = queue
            yield
        else:
            pool = await create_pool(RedisSettings.from_dsn(str(settings.redis_url)))
            app.state.queue = pool
            yield
            await pool.aclose()
        await engine.dispose()

    app = FastAPI(title="Teky", version=__version__, lifespan=lifespan)
    app.state.settings = settings
    app.state.llm = llm or AnthropicLLM(settings)
    app.add_middleware(SplitCORS, settings=settings)
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=LOCAL_HOSTS)
    register_error_handlers(app)
    app.include_router(health.router)
    app.include_router(api_router)
    return app
