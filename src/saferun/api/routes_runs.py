"""Run endpoints: create, read, download output files, cancel (SPEC 8.4)."""

from __future__ import annotations

import hashlib
import time
import uuid
from decimal import Decimal
from urllib.parse import quote

from fastapi import APIRouter, Header, Request
from fastapi.responses import JSONResponse, StreamingResponse
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from saferun.api import admission
from saferun.api.auth import ApiKeyDep
from saferun.api.auth_cache import KeyInfo
from saferun.api.errors import ApiError
from saferun.api.routes_sessions import get_owned_session
from saferun.api.state import ApiState, get_state
from saferun.db import repo
from saferun.db.models import Run
from saferun.sandbox.classify import TERMINAL_STATUSES
from saferun.sandbox.files import UnsafePathError, validate_relative_path
from saferun.schemas.runs import (
    OutputFileOut,
    RunAccepted,
    RunCreate,
    RunOut,
    TimingsOut,
)
from saferun.storage.blobstore import new_blob_key

router = APIRouter(prefix="/v1", tags=["runs"])

IDEMPOTENCY_KEY_MAX = 128
WAIT_EXTRA_S = 15


def _check_idempotency_key(value: str | None) -> str | None:
    if value is None:
        return None
    if not value or len(value) > IDEMPOTENCY_KEY_MAX or not value.isprintable():
        raise ApiError(
            400,
            "invalid_idempotency_key",
            f"Idempotency-Key must be 1-{IDEMPOTENCY_KEY_MAX} printable characters",
        )
    return value


async def run_to_out(db: AsyncSession, run: Run) -> RunOut:
    """Database row -> API representation."""
    files = await repo.list_run_files(db, run.id, "out")
    return RunOut(
        run_id=run.id,
        status=run.status,
        exit_code=run.exit_code,
        stdout=run.stdout,
        stderr=run.stderr,
        output_truncated=run.output_truncated,
        output_files=[
            OutputFileOut(path=f.path, size_bytes=f.size_bytes, sha256=f.sha256) for f in files
        ],
        timings_ms=TimingsOut(
            queue_wait=run.queue_wait_ms,
            sandbox_start=run.sandbox_start_ms,
            exec=run.exec_ms,
            total=run.total_ms,
        ),
        start_kind=run.start_kind,
        runtime=run.runtime,
        network=run.network_mode,
        session_id=run.session_id,
        error_reason=run.error_reason,
        attempt=run.attempt,
        created_at=run.created_at,
        started_at=run.started_at,
        finished_at=run.finished_at,
    )


async def _load_owned_run(state: ApiState, run_id: uuid.UUID, key: KeyInfo) -> RunOut:
    async with state.db() as db:
        run = await repo.get_run(db, run_id)
        # Someone else's run looks exactly like a missing run: no information leak.
        if run is None or run.api_key_id != key.id:
            raise ApiError(404, "not_found", "Run not found")
        return await run_to_out(db, run)


async def wait_for_run(
    state: ApiState, run_id: uuid.UUID, key: KeyInfo, timeout_s: float
) -> RunOut:
    """Wait until the run is finished or ``timeout_s`` passes; return its latest state.

    Blocks on the run's live-output stream (woken by new output and by the final
    ``end`` event) instead of polling; the database stays the source of truth.
    """
    deadline = time.monotonic() + timeout_s
    last_id = "0-0"
    while True:
        out = await _load_owned_run(state, run_id, key)
        remaining = deadline - time.monotonic()
        if out.status in TERMINAL_STATUSES or remaining <= 0:
            return out
        last_id = await admission.wait_for_log_end(state, run_id, min(remaining, 5.0), last_id)


def _respond(out: RunOut, *, replayed: bool = False) -> JSONResponse:
    headers = {"Idempotent-Replayed": "true"} if replayed else None
    if out.status in TERMINAL_STATUSES:
        return JSONResponse(out.model_dump(mode="json"), status_code=200, headers=headers)
    accepted = RunAccepted(run_id=out.run_id, status=out.status)
    return JSONResponse(accepted.model_dump(mode="json"), status_code=202, headers=headers)


async def _replay(
    state: ApiState, existing: Run, body: RunCreate, key: KeyInfo, code_sha: str
) -> JSONResponse:
    if existing.code_sha256 != code_sha:
        raise ApiError(
            409,
            "idempotency_key_reused",
            "This Idempotency-Key was already used for a different request",
        )
    if body.wait:
        out = await wait_for_run(state, existing.id, key, existing.timeout_s + WAIT_EXTRA_S)
    else:
        out = await _load_owned_run(state, existing.id, key)
    return _respond(out, replayed=True)


@router.post(
    "/runs",
    status_code=202,
    response_model=RunOut,
    responses={202: {"model": RunAccepted}, 400: {}, 401: {}, 404: {}, 409: {}, 413: {}, 429: {}},
    summary="Create a run",
)
async def create_run(
    body: RunCreate,
    request: Request,
    key: KeyInfo = ApiKeyDep,
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
) -> JSONResponse:
    """Queue code for execution. With ``wait=true`` the response is the finished
    run (200) when it completes within ``timeout_s + 15`` s, else 202."""
    state = get_state(request)
    idem = _check_idempotency_key(idempotency_key)
    code_sha = hashlib.sha256(body.code.encode("utf-8")).hexdigest()
    await admission.check_rate_limit(state, key)

    if idem is not None:
        async with state.db() as db:
            existing = await repo.get_run_by_idempotency_key(db, key.id, idem)
        if existing is not None:
            return await _replay(state, existing, body, key, code_sha)

    run_id = uuid.uuid4()
    session_id = body.session_id
    memory_mb, cpus, pids = body.memory_mb, body.cpus, body.pids
    if session_id is not None:
        session = await get_owned_session(state, session_id, key)
        if session.status != "active":
            code = "session_not_ready" if session.status == "starting" else "session_not_active"
            raise ApiError(
                409, code, f"Session is {session.status}", {"session_status": session.status}
            )
        # Limits are the session's (fixed at creation); network is always none.
        memory_mb, cpus, pids = session.memory_mb, float(session.cpus), session.pids
        await admission.acquire_session_lock(state, session_id, run_id, body.timeout_s)
    try:
        await admission.acquire_concurrency_slot(state, key, run_id)
    except BaseException:
        if session_id is not None:
            await admission.release_session_lock(state, session_id, run_id)
        raise
    try:
        async with state.db() as db:
            run = Run(
                id=run_id,
                api_key_id=key.id,
                session_id=body.session_id,
                idempotency_key=idem,
                language=body.language,
                code=body.code,
                code_sha256=code_sha,
                timeout_s=body.timeout_s,
                memory_mb=memory_mb,
                cpus=Decimal(str(cpus)),
                pids=pids,
                network_mode=body.network,
                runtime=state.settings.runtime,
            )
            db.add(run)
            await db.flush()
            for path, content in body.decoded_files.items():
                blob_key = new_blob_key(run_id, "in")
                await state.blobs.put(blob_key, content)
                await repo.add_run_file(
                    db,
                    run_id=run_id,
                    direction="in",
                    path=path,
                    size_bytes=len(content),
                    sha256=hashlib.sha256(content).hexdigest(),
                    blob_key=blob_key,
                )
            await db.commit()
    except IntegrityError:
        # Two requests with the same Idempotency-Key raced; the other one won.
        await state.blobs.delete_prefix(f"runs/{run_id}")
        await admission.release_concurrency_slot(state, key.id, run_id)
        if session_id is not None:
            await admission.release_session_lock(state, session_id, run_id)
        async with state.db() as db:
            existing = await repo.get_run_by_idempotency_key(db, key.id, idem or "")
        if existing is None:
            raise
        return await _replay(state, existing, body, key, code_sha)
    except BaseException:
        await admission.release_concurrency_slot(state, key.id, run_id)
        if session_id is not None:
            await admission.release_session_lock(state, session_id, run_id)
        raise

    await admission.enqueue_run(state, run_id, key, session_id)

    if body.wait:
        out = await wait_for_run(state, run_id, key, body.timeout_s + WAIT_EXTRA_S)
        return _respond(out)
    return JSONResponse(
        RunAccepted(run_id=run_id, status="queued").model_dump(mode="json"), status_code=202
    )


@router.get("/runs/{run_id}", response_model=RunOut, summary="Get a run")
async def get_run(run_id: uuid.UUID, request: Request, key: KeyInfo = ApiKeyDep) -> RunOut:
    return await _load_owned_run(get_state(request), run_id, key)


@router.get(
    "/runs/{run_id}/files/{path:path}",
    summary="Download an output file",
    response_class=StreamingResponse,
)
async def download_file(
    run_id: uuid.UUID, path: str, request: Request, key: KeyInfo = ApiKeyDep
) -> StreamingResponse:
    """Always served as an attachment with a binary type: never rendered as HTML."""
    state = get_state(request)
    try:
        validate_relative_path(path)
    except UnsafePathError as exc:
        raise ApiError(400, "invalid_path", str(exc)) from None
    async with state.db() as db:
        run = await repo.get_run(db, run_id)
        if run is None or run.api_key_id != key.id:
            raise ApiError(404, "not_found", "Run not found")
        row = await repo.get_output_file(db, run_id, path)
    if row is None:
        raise ApiError(404, "not_found", "File not found")
    filename = path.rsplit("/", 1)[-1]
    ascii_name = filename.encode("ascii", "replace").decode().replace('"', "_")
    headers = {
        "Content-Disposition": (
            f"attachment; filename=\"{ascii_name}\"; filename*=UTF-8''{quote(filename)}"
        ),
        "Content-Length": str(row.size_bytes),
        "X-Content-Type-Options": "nosniff",
        "Content-Security-Policy": "default-src 'none'; sandbox",
        "X-SafeRun-SHA256": row.sha256,
    }
    return StreamingResponse(
        state.blobs.stream(row.blob_key), media_type="application/octet-stream", headers=headers
    )


@router.post(
    "/runs/{run_id}/cancel", status_code=202, response_model=RunAccepted, summary="Cancel a run"
)
async def cancel_run(run_id: uuid.UUID, request: Request, key: KeyInfo = ApiKeyDep) -> JSONResponse:
    """Best effort: a queued run is cancelled at once; a running one is stopped by
    its worker (the sandbox is destroyed)."""
    state = get_state(request)
    async with state.db() as db:
        run = await repo.get_run(db, run_id)
        if run is None or run.api_key_id != key.id:
            raise ApiError(404, "not_found", "Run not found")
        if run.status in TERMINAL_STATUSES:
            return JSONResponse(
                RunAccepted(run_id=run_id, status=run.status).model_dump(mode="json"), 200
            )
        cancelled_now = await repo.cancel_queued_run(db, run_id)
        await db.commit()
    if cancelled_now:
        await admission.cancelled_before_start(state, run_id, key, run.session_id)
        status = "cancelled"
    else:
        await admission.request_cancel(state, run_id)
        status = "running"
    return JSONResponse(RunAccepted(run_id=run_id, status=status).model_dump(mode="json"), 202)
