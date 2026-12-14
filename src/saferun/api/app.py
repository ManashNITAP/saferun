"""FastAPI application factory.

Run with:  uvicorn saferun.api.app:create_app --factory --host 0.0.0.0 --port 8000
"""

from __future__ import annotations

import asyncio
import socket
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI

from saferun import __version__
from saferun.api import routes_admin, routes_ops, routes_runs
from saferun.api.auth_cache import AuthCache, KeyInfo
from saferun.api.errors import install_error_handlers
from saferun.api.middleware import BodySizeLimitMiddleware
from saferun.api.state import ApiState
from saferun.config import Settings, get_settings
from saferun.db.session import make_engine, make_session_factory
from saferun.logging import configure_logging, get_logger
from saferun.schemas.runs import RunCreate
from saferun.storage.blobstore import LocalBlobStore

log = get_logger(__name__)

DESCRIPTION = """
SafeRun runs untrusted Python from AI agents inside fresh, isolated, resource-limited,
network-restricted sandboxes. Authenticate with `Authorization: Bearer <api_key>`.

Code runs as `/workspace/main.py`; input files land next to it; **files written to
`/workspace/out/` are returned** as output files.
"""


def install_inline_execution(state: ApiState) -> None:
    """Phase 2 only: execute runs in a background task inside the API process.

    Simple, but the API then needs the Docker socket and shares its CPU and event
    loop with sandbox management. Phase 3 replaces this with a queue + workers.
    """
    from saferun.sandbox.docker_runtime import DockerRuntime
    from saferun.worker.executor import Services, execute_run

    svc = Services(
        settings=state.settings,
        db=state.db,
        runtime=DockerRuntime(state.settings.runtime),
        blobs=state.blobs,
        worker_id=f"api-inline-{socket.gethostname()}",
    )
    tasks: set[asyncio.Task[str | None]] = set()

    async def dispatch(_: ApiState, run_id: uuid.UUID, __: KeyInfo, ___: RunCreate) -> None:
        task = asyncio.create_task(execute_run(svc, run_id))
        tasks.add(task)
        task.add_done_callback(tasks.discard)

    state.extras["dispatch"] = dispatch


def create_app(settings: Settings | None = None) -> FastAPI:
    """Build the API app. ``settings`` is injectable for tests."""
    settings = settings or get_settings()
    configure_logging(settings.log_level, settings.log_json)

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        engine = make_engine(settings.database_url)
        state = ApiState(
            settings=settings,
            engine=engine,
            db=make_session_factory(engine),
            blobs=LocalBlobStore(settings.blob_dir),
            auth_cache=AuthCache(settings.auth_cache_ttl_seconds),
        )
        install_inline_execution(state)
        app.state.saferun = state
        log.info("api_started", version=__version__)
        try:
            yield
        finally:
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
    app.include_router(routes_admin.router)
    app.include_router(routes_ops.router)
    return app
