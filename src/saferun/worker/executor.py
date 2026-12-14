"""Execute one run end to end (SPEC 8.8).

Steps: claim the run in Postgres (``queued -> running``), get a sandbox, upload
code and files, run with limits while streaming output, collect output files,
record the result, then destroy the sandbox.

Ordering detail: the result is written *before* the sandbox is destroyed, because
container removal is slow on some hosts (~2 s on Docker Desktop) and the client
should not wait for cleanup.
"""

from __future__ import annotations

import asyncio
import hashlib
import time
import uuid
from dataclasses import dataclass

import structlog
from redis.asyncio import Redis
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from saferun.config import Settings
from saferun.db import repo
from saferun.db.models import Run
from saferun.logging import get_logger
from saferun.queue import keys
from saferun.queue.lua import Scripts
from saferun.sandbox import default_spec
from saferun.sandbox.docker_runtime import DockerRuntime
from saferun.sandbox.runner import RunOutcome, run_code
from saferun.sandbox.runtime import SandboxError, SandboxHandle
from saferun.storage.blobstore import BlobStore, new_blob_key
from saferun.worker.livelog import LiveLog

log = get_logger(__name__)


@dataclass
class Services:
    """Everything the executor needs. Built once per worker process."""

    settings: Settings
    db: async_sessionmaker[AsyncSession]
    runtime: DockerRuntime
    blobs: BlobStore
    worker_id: str
    redis: Redis
    scripts: Scripts


async def _watch_cancel(svc: Services, run_id: uuid.UUID, cancel: asyncio.Event) -> None:
    """Poll the cancel flag the API sets for running runs (every 0.5 s)."""
    while not cancel.is_set():
        try:
            if await svc.redis.exists(keys.cancel_flag(run_id)):
                cancel.set()
                return
        except Exception as exc:  # Redis hiccup: keep running, try again
            log.warning("cancel_poll_failed", error=str(exc))
        await asyncio.sleep(0.5)


async def _load_inputs(svc: Services, run_id: uuid.UUID) -> dict[str, bytes]:
    async with svc.db() as db:
        rows = await repo.list_run_files(db, run_id, "in")
    return {row.path: await svc.blobs.get(row.blob_key) for row in rows}


async def _store_outputs(
    svc: Services, db: AsyncSession, run_id: uuid.UUID, files: dict[str, bytes]
) -> None:
    for path, content in sorted(files.items()):
        key = new_blob_key(run_id, "out")
        await svc.blobs.put(key, content)
        await repo.add_run_file(
            db,
            run_id=run_id,
            direction="out",
            path=path,
            size_bytes=len(content),
            sha256=hashlib.sha256(content).hexdigest(),
            blob_key=key,
        )


async def _create_cold(svc: Services, run: Run) -> SandboxHandle:
    spec = default_spec(
        svc.runtime.name,
        svc.settings.sandbox_image,
        memory_mb=run.memory_mb,
        cpus=float(run.cpus),
        pids=run.pids,
        labels={
            "saferun.kind": "run",
            "saferun.worker": svc.worker_id,
            "saferun.run_id": str(run.id),
            "saferun.created_at": str(int(time.time())),
        },
    )
    return await svc.runtime.create(spec)


async def execute_run(svc: Services, run_id: uuid.UUID) -> str | None:
    """Claim and execute ``run_id``. Returns the final status, or None if not claimed."""
    async with svc.db() as db:
        run = await repo.claim_run(db, run_id, svc.worker_id, svc.runtime.name)
        await db.commit()
    if run is None:
        log.info("run_not_claimed", run_id=str(run_id))  # duplicate delivery or cancelled
        return None

    with structlog.contextvars.bound_contextvars(run_id=str(run_id), worker_id=svc.worker_id):
        log.info("run_started", attempt=run.attempt, runtime=svc.runtime.name)
        livelog = LiveLog(svc.redis, run.id, svc.settings.run_log_ttl_seconds)
        cancel = asyncio.Event()
        watcher = asyncio.create_task(_watch_cancel(svc, run.id, cancel))
        handle: SandboxHandle | None = None
        status, exit_code = "error", None
        try:
            inputs = await _load_inputs(svc, run.id)
            t0 = time.monotonic()
            handle = await _create_cold(svc, run)
            start_kind = "cold"
            sandbox_start_ms = int((time.monotonic() - t0) * 1000)
            outcome = await run_code(
                svc.runtime,
                handle,
                code=run.code,
                files=inputs,
                timeout_s=run.timeout_s,
                on_chunk=livelog.chunk,
                cancel=cancel,
            )
            exit_code = outcome.exit_code
            status = await _record(svc, run, outcome, start_kind, sandbox_start_ms)
        except SandboxError as exc:
            log.warning("run_platform_error", reason=exc.reason, error=str(exc))
            status = await _record_error(svc, run, exc.reason)
        except Exception:
            log.exception("run_internal_error")
            status = await _record_error(svc, run, "internal_error")
        finally:
            watcher.cancel()
            if status != "discarded":
                await _after_finish(svc, run, livelog, status, exit_code)
            # Cleanup last: the client already has its result.
            if handle is not None:
                await svc.runtime.destroy(handle)
        log.info("run_finished", status=status)
        return status


async def _after_finish(
    svc: Services, run: Run, livelog: LiveLog, status: str, exit_code: int | None
) -> None:
    """Redis side effects once the database holds the final state."""
    try:
        await livelog.end(status, exit_code)  # wakes WebSockets and wait=true callers
        await svc.scripts.release_slot(run.api_key_id, run.id)
        await svc.redis.delete(keys.cancel_flag(run.id))
    except Exception as exc:  # the reaper cleans stale slots if this fails
        log.warning("after_finish_failed", error=str(exc))


async def _record(
    svc: Services, run: Run, outcome: RunOutcome, start_kind: str, sandbox_start_ms: int
) -> str:
    async with svc.db() as db:
        await _store_outputs(svc, db, run.id, outcome.files)
        finished = await repo.finish_run(
            db,
            run.id,
            svc.worker_id,
            status=outcome.status,
            exit_code=outcome.exit_code,
            stdout=outcome.stdout,
            stderr=outcome.stderr,
            output_truncated=outcome.truncated,
            error_reason=outcome.error_reason,
            start_kind=start_kind,
            sandbox_start_ms=sandbox_start_ms,
            exec_ms=outcome.exec_ms,
        )
        if finished is None:
            # Someone else owns this run now (we were presumed dead). Drop our result.
            await db.rollback()
            log.warning("run_result_discarded")
            return "discarded"
        await db.commit()
    return outcome.status


async def _record_error(svc: Services, run: Run, reason: str) -> str:
    async with svc.db() as db:
        done = await repo.finish_run(db, run.id, svc.worker_id, status="error", error_reason=reason)
        await db.commit()
    return "error" if done else "discarded"
