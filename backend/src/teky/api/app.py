from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from arq import create_pool
from arq.connections import RedisSettings
from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from teky import __version__
from teky.api.errors import register_error_handlers
from teky.api.routes import api_router, health
from teky.config import Settings, get_settings
from teky.db.session import create_engine, create_sessionmaker
from teky.logging import configure_logging
from teky.worker.queue import JobQueue


def create_app(settings: Settings | None = None, *, queue: JobQueue | None = None) -> FastAPI:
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
    app.add_middleware(
        CORSMiddleware,
        allow_origins=[settings.web_origin],
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )
    register_error_handlers(app)
    app.include_router(health.router)
    app.include_router(api_router)
    return app
