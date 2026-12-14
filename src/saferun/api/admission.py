"""Admission control and queue hand-off for new runs (SPEC 8.13, 8.5).

Order for ``POST /v1/runs``: auth -> validation -> **rate limit** -> idempotency
check -> **concurrency slot** -> insert row -> **enqueue**.
"""

from __future__ import annotations

import math
import uuid
from typing import Any

from saferun.api.auth_cache import KeyInfo
from saferun.api.errors import ApiError
from saferun.api.state import ApiState
from saferun.db import repo
from saferun.logging import get_logger
from saferun.queue import keys, streams
from saferun.queue.client import MAX_BLOCK_MS
from saferun.worker.livelog import publish_end

log = get_logger(__name__)


async def check_rate_limit(state: ApiState, key: KeyInfo) -> None:
    """Token bucket per API key; 429 with ``Retry-After`` when empty."""
    allowed, retry_ms = await state.scripts.take_token(key.id, key.rate_per_minute)
    if not allowed:
        on_limited = state.extras.get("on_rate_limited")
        if on_limited is not None:
            on_limited()
        retry_s = max(1, math.ceil(retry_ms / 1000))
        raise ApiError(
            429,
            "rate_limited",
            f"Too many requests: limit is {key.rate_per_minute} per minute",
            {"retry_after_s": retry_s},
            headers={"Retry-After": str(retry_s)},
        )


async def acquire_concurrency_slot(state: ApiState, key: KeyInfo, run_id: uuid.UUID) -> None:
    """Each key may have at most ``max_concurrent`` runs queued or running."""
    if not await state.scripts.acquire_slot(key.id, key.max_concurrent, run_id):
        on_limited = state.extras.get("on_rate_limited")
        if on_limited is not None:
            on_limited()
        raise ApiError(
            429,
            "concurrency_limited",
            f"Too many active runs: limit is {key.max_concurrent} at a time",
            {"max_concurrent": key.max_concurrent, "retry_after_s": 1},
            headers={"Retry-After": "1"},
        )


async def release_concurrency_slot(state: ApiState, key_id: uuid.UUID, run_id: uuid.UUID) -> None:
    await state.scripts.release_slot(key_id, run_id)


# A session run holds the session lock from admission until it finishes. The
# lock's expiry covers time spent in the queue too; the worker renews it to the
# run's own deadline when it starts (and refuses to run if someone else holds it).
SESSION_LOCK_QUEUE_MARGIN_S = 600


async def acquire_session_lock(
    state: ApiState, session_id: uuid.UUID, run_id: uuid.UUID, timeout_s: int
) -> None:
    """One run at a time per session (SPEC 8.10): 409 ``session_busy`` otherwise."""
    ok = await state.redis.set(
        keys.session_lock(session_id),
        str(run_id),
        nx=True,
        ex=timeout_s + SESSION_LOCK_QUEUE_MARGIN_S,
    )
    if not ok:
        raise ApiError(
            409,
            "session_busy",
            "Another run is using this session; retry when it has finished",
            {"session_id": str(session_id)},
            headers={"Retry-After": "1"},
        )


async def release_session_lock(state: ApiState, session_id: uuid.UUID, run_id: uuid.UUID) -> None:
    await state.scripts.release_lock(keys.session_lock(session_id), str(run_id))


async def enqueue_run(
    state: ApiState, run_id: uuid.UUID, key: KeyInfo, session_id: uuid.UUID | None = None
) -> None:
    """Hand the run to the workers. On failure the run is marked ``error``."""
    try:
        await streams.enqueue(state.redis, kind="run", run_id=str(run_id))
    except Exception as exc:
        log.error("enqueue_failed", run_id=str(run_id), error=str(exc))
        async with state.db() as db:
            await repo.fail_run(db, run_id, "enqueue_failed", from_statuses=("queued",))
            await db.commit()
        await release_concurrency_slot(state, key.id, run_id)
        if session_id is not None:
            await release_session_lock(state, session_id, run_id)
        raise ApiError(503, "unavailable", "Queue unavailable, try again") from exc


async def wait_for_log_end(
    state: ApiState, run_id: uuid.UUID, timeout_s: float, last_id: str
) -> str:
    """Block on the run's live-output stream until its ``end`` event or ``timeout_s``.

    Returns the last stream id seen so the caller can continue from there.
    """
    resp: Any = await state.redis.xread(
        {keys.run_log(run_id): last_id},
        block=min(MAX_BLOCK_MS, max(1, int(timeout_s * 1000))),
        count=500,
    )
    for _stream, entries in resp or []:
        for entry_id, _fields in entries:
            last_id = str(entry_id)
    return last_id


async def request_cancel(state: ApiState, run_id: uuid.UUID) -> None:
    """Ask the worker running ``run_id`` to stop it (it polls this flag)."""
    await state.redis.set(keys.cancel_flag(run_id), "1", ex=300)


async def cancelled_before_start(
    state: ApiState, run_id: uuid.UUID, key: KeyInfo, session_id: uuid.UUID | None = None
) -> None:
    """A queued run was cancelled by the API: free its slot (and session) and notify."""
    await release_concurrency_slot(state, key.id, run_id)
    if session_id is not None:
        await release_session_lock(state, session_id, run_id)
    await publish_end(
        state.redis, keys.run_log(run_id), "cancelled", None, state.settings.run_log_ttl_seconds
    )
