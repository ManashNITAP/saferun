"""``/v1/sessions``: long-lived sandboxes that keep files between runs (SPEC 8.10).

The API has no Docker access (ADR 0005), so it cannot create the container
itself. ``POST`` writes a ``starting`` row and enqueues a ``session_create`` job;
a worker creates the container and flips the row to ``active`` (ADR 0029). The
request waits for that (normally a few seconds) so a client can use the session
right away; if it takes longer than 30 s it gets 202 and can poll ``GET``.
"""

from __future__ import annotations

import asyncio
import time
import uuid

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from saferun.api import admission
from saferun.api.auth import ApiKeyDep
from saferun.api.auth_cache import KeyInfo
from saferun.api.errors import ApiError
from saferun.api.state import ApiState, get_state
from saferun.db import repo
from saferun.db.models import SandboxSession
from saferun.logging import get_logger
from saferun.metrics import RATE_LIMITED
from saferun.queue import streams
from saferun.schemas.sessions import SessionCreate, SessionOut

log = get_logger(__name__)
router = APIRouter(prefix="/v1", tags=["sessions"])

CREATE_WAIT_S = 30.0
POLL_S = 0.2


def to_out(s: SandboxSession) -> SessionOut:
    return SessionOut(
        session_id=s.id,
        status=s.status,
        error_reason=s.error_reason,
        runtime=s.runtime,
        idle_timeout_s=s.idle_timeout_s,
        memory_mb=s.memory_mb,
        cpus=float(s.cpus),
        pids=s.pids,
        created_at=s.created_at,
        last_used_at=s.last_used_at,
        expires_at=s.expires_at,
        closed_at=s.closed_at,
    )


def _json(s: SandboxSession, status_code: int) -> JSONResponse:
    return JSONResponse(to_out(s).model_dump(mode="json"), status_code=status_code)


async def get_owned_session(state: ApiState, session_id: uuid.UUID, key: KeyInfo) -> SandboxSession:
    """The session if it belongs to ``key``; 404 otherwise (never 403: no probing)."""
    async with state.db() as db:
        s = await repo.get_session(db, session_id)
    if s is None or s.api_key_id != key.id:
        raise ApiError(404, "session_not_found", "Session not found")
    return s


@router.post("/sessions", status_code=201, response_model=SessionOut, summary="Create a session")
async def create_session(
    body: SessionCreate, request: Request, key: KeyInfo = ApiKeyDep
) -> JSONResponse:
    state = get_state(request)
    await admission.check_rate_limit(state, key)
    async with state.db() as db:
        s = await repo.create_session(
            db,
            api_key_id=key.id,
            runtime=state.settings.runtime,
            idle_timeout_s=body.idle_timeout_s,
            memory_mb=body.memory_mb,
            cpus=body.cpus,
            pids=body.pids,
            max_open=key.max_concurrent,
        )
        if s is None:
            RATE_LIMITED.labels(reason="sessions").inc()
            raise ApiError(
                429,
                "session_limited",
                f"Too many open sessions: limit is {key.max_concurrent}",
                {"max_sessions": key.max_concurrent},
                headers={"Retry-After": "5"},
            )
        await db.commit()
    log.info("session_requested", session_id=str(s.id), api_key_prefix=key.prefix)
    try:
        await streams.enqueue(state.redis, kind="session_create", session_id=str(s.id))
    except Exception as exc:
        async with state.db() as db:
            await repo.fail_starting_session(db, s.id, "enqueue_failed")
            await db.commit()
        raise ApiError(503, "unavailable", "Queue unavailable, try again") from exc

    deadline = time.monotonic() + CREATE_WAIT_S
    current = s
    while current.status == "starting" and time.monotonic() < deadline:
        await asyncio.sleep(POLL_S)
        async with state.db() as db:
            current = await repo.get_session(db, s.id) or current
    if current.status == "active":
        return _json(current, 201)
    if current.status == "starting":
        return _json(current, 202)
    raise ApiError(
        503,
        "session_create_failed",
        "The session sandbox could not be created",
        {"session_id": str(s.id), "error_reason": current.error_reason},
    )


@router.get("/sessions/{session_id}", response_model=SessionOut, summary="Get a session")
async def get_session(
    session_id: uuid.UUID, request: Request, key: KeyInfo = ApiKeyDep
) -> JSONResponse:
    s = await get_owned_session(get_state(request), session_id, key)
    return _json(s, 200)


@router.delete("/sessions/{session_id}", response_model=SessionOut, summary="Close a session")
async def close_session(
    session_id: uuid.UUID, request: Request, key: KeyInfo = ApiKeyDep
) -> JSONResponse:
    """Marks the session closed at once (no new runs) and asks a worker to destroy
    its sandbox. A run already executing in it finishes first; its worker then
    destroys the sandbox. The reaper is the backstop for both."""
    state = get_state(request)
    await get_owned_session(state, session_id, key)
    async with state.db() as db:
        closed = await repo.close_session(db, session_id, "closed")
        await db.commit()
    if closed:
        log.info("session_closed", session_id=str(session_id), api_key_prefix=key.prefix)
        try:
            await streams.enqueue(state.redis, kind="session_close", session_id=str(session_id))
        except Exception as exc:  # the reaper destroys closed sessions' sandboxes anyway
            log.warning("session_close_enqueue_failed", error=str(exc))
    s = await get_owned_session(state, session_id, key)
    return _json(s, 200)
