"""FastAPI application factory.

Run with:  uvicorn saferun.api.app:create_app --factory --host 0.0.0.0 --port 8000
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI
from redis.asyncio import Redis

from saferun import __version__
from saferun.api import routes_admin, routes_ops, routes_runs, routes_sessions, ws
from saferun.api.auth_cache import AuthCache
from saferun.api.errors import install_error_handlers
from saferun.api.middleware import BodySizeLimitMiddleware
from saferun.api.state import ApiState
from saferun.config import Settings, get_settings
from saferun.db.session import make_engine, make_session_factory
from saferun.logging import configure_logging, get_logger
from saferun.queue import streams
from saferun.queue.client import make_redis
from saferun.queue.lua import Scripts
from saferun.storage.blobstore import LocalBlobStore

log = get_logger(__name__)

DESCRIPTION = """
SafeRun runs untrusted Python from AI agents inside fresh, isolated, resource-limited,
network-restricted sandboxes. Authenticate with `Authorization: Bearer <api_key>`.

Code runs as `/workspace/main.py`; input files land next to it; **files written to
`/workspace/out/` are returned** as output files.
"""


def create_app(settings: Settings | None = None) -> FastAPI:
    """Build the API app. ``settings`` is injectable for tests."""
    settings = settings or get_settings()
    configure_logging(settings.log_level, settings.log_json)

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        engine = make_engine(settings.database_url)
        redis: Redis = make_redis(settings.redis_url)
        state = ApiState(
            settings=settings,
            engine=engine,
            db=make_session_factory(engine),
            blobs=LocalBlobStore(settings.blob_dir),
            auth_cache=AuthCache(settings.auth_cache_ttl_seconds),
            redis=redis,
            scripts=Scripts(redis),
        )
        await streams.ensure_group(redis)
        app.state.saferun = state
        if settings.admin_token in ("", "change-me"):
            log.warning("admin_api_disabled", hint="set SAFERUN_ADMIN_TOKEN")
        log.info("api_started", version=__version__)
        try:
            yield
        finally:
            await redis.aclose()
            await engine.dispose()

    app = FastAPI(
        title="SafeRun",
        version=__version__,
        description=DESCRIPTION,
        lifespan=lifespan,
    )
    app.add_middleware(BodySizeLimitMiddleware, max_bytes=settings.max_body_bytes)
    install_error_handlers(app)
    app.include_router(routes_runs.router)
    app.include_router(routes_sessions.router)
    app.include_router(ws.router)
    app.include_router(routes_admin.router)
    app.include_router(routes_ops.router)
    return app
