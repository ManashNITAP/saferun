"""Execute one run end to end (SPEC 8.8).

Steps: claim the run in Postgres (``queued -> running``), get a sandbox (the
session's, a warm one from the pool, or a new cold one), upload code and files,
run with limits while streaming output, collect output files, record the result,
then destroy the sandbox (one-shot) or keep it (session).

Ordering detail: the result is written *before* the sandbox is destroyed, because
container removal is slow on some hosts (~2 s on Docker Desktop) and the client
should not wait for cleanup.
"""

from __future__ import annotations

import asyncio
import hashlib
import time
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from functools import partial

import structlog
from redis.asyncio import Redis
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from saferun import limits
from saferun.config import Settings
from saferun.db import repo
from saferun.db.models import Run
from saferun.logging import get_logger
from saferun.metrics import (
    ACTIVE_SANDBOXES,
    OUTPUT_TRUNCATED,
    QUEUE_WAIT,
    RUN_DURATION,
    RUNS_TOTAL,
    SANDBOX_START,
)
from saferun.queue import keys
from saferun.queue.lua import Scripts
from saferun.sandbox import default_spec
from saferun.sandbox.docker_runtime import DockerRuntime
from saferun.sandbox.network import NetworkManager, proxy_env
from saferun.sandbox.pool import WarmPool
from saferun.sandbox.runner import RunOutcome, run_code
from saferun.sandbox.runtime import SandboxError, SandboxHandle
from saferun.sandbox.sessions import session_handle, session_spec
from saferun.storage.blobstore import BlobStore, new_blob_key
from saferun.worker.livelog import LiveLog

log = get_logger(__name__)


CLEANUP_CONCURRENCY = 8  # sandbox teardowns in flight per worker


class Cleanup:
    """Sandbox teardown off the run's critical path (ADR 0036).

    Removing a container takes seconds on Docker Desktop. Done inside the run, it
    held a worker slot, so under load new runs waited in the queue for other runs'
    cleanup (measured: 6-7 s queue waits). Teardown now runs as background tasks,
    at most ``limit`` at a time so a burst does not flood the Docker daemon. If the
    worker dies first, the reaper removes containers of finished runs and unused
    run networks.
    """

    def __init__(self, limit: int = CLEANUP_CONCURRENCY) -> None:
        self._sem = asyncio.Semaphore(limit)
        self._tasks: set[asyncio.Task[None]] = set()

    def submit(self, make: Callable[[], Awaitable[None]], what: str) -> None:
        task = asyncio.create_task(self._run(make, what))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def _run(self, make: Callable[[], Awaitable[None]], what: str) -> None:
        async with self._sem:
            try:
                await make()
            except Exception:
                log.exception("cleanup_failed", what=what)

    @property
    def pending(self) -> int:
        return len(self._tasks)

    async def drain(self, timeout_s: float) -> None:
        """Wait (bounded) for queued teardowns, e.g. on shutdown."""
        if self._tasks:
            await asyncio.wait(set(self._tasks), timeout=timeout_s)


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
    pool: WarmPool | None = None
    networks: NetworkManager | None = None
    cleanup: Cleanup = field(default_factory=Cleanup)


@dataclass
class _Sandbox:
    """The sandbox chosen for a run, and how we got it."""

    handle: SandboxHandle
    start_kind: str  # warm | cold | session
    start_ms: int
    oom_baseline: int | None  # cgroup OOM-kill count before the run
    single_use: bool  # destroy after the run (False only for sessions)
    network: str | None = None  # per-run network to remove afterwards (allowlist)


def is_default_profile(run: Run) -> bool:
    """Pool sandboxes have default limits and no network; only such runs use them."""
    return (
        run.session_id is None
        and run.network_mode == "none"
        and run.memory_mb == limits.MEMORY_MB_DEFAULT
        and float(run.cpus) == limits.CPUS_DEFAULT
        and run.pids == limits.PIDS_DEFAULT
    )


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


async def _session_sandbox(svc: Services, run: Run) -> _Sandbox:
    t0 = time.monotonic()
    assert run.session_id is not None
    async with svc.db() as db:
        s = await repo.get_session(db, run.session_id)
    if s is None or s.status != "active" or not s.container_id:
        raise SandboxError("session_unavailable", "the session is not active")
    # Re-check the session lock taken by the API and extend it to this run's own
    # deadline. If it expired while the run sat in the queue and another run took
    # it, refuse: two runs must never share a session at the same time.
    lock_ttl_ms = (run.timeout_s + limits.WATCHDOG_GRACE_S + 60) * 1000
    if not await svc.scripts.claim_lock(keys.session_lock(s.id), str(run.id), lock_ttl_ms):
        raise SandboxError("session_busy", "another run holds the session lock")
    spec = session_spec(
        svc.runtime.name,
        svc.settings.sandbox_image,
        session_id=str(s.id),
        worker_id=svc.worker_id,
        memory_mb=s.memory_mb,
        cpus=float(s.cpus),
        pids=s.pids,
    )
    h = session_handle(s.container_id, spec, s.created_at.timestamp())
    if not await svc.runtime.is_running(h):
        async with svc.db() as db:
            await repo.close_session(db, s.id, "error", "sandbox_gone")
            await db.commit()
        raise SandboxError("session_unavailable", "the session's sandbox is gone")
    # The OOM counter is cumulative for the container: compare against this run's start.
    baseline = await svc.runtime.oom_kill_count(h)
    return _Sandbox(h, "session", _ms_since(t0), baseline, single_use=False)


# How long an allowlist run may wait for one of ALLOWLIST_MAX_CONCURRENT slots.
ALLOWLIST_WAIT_S = 120


async def _allowlist_sandbox(svc: Services, run: Run) -> _Sandbox:
    """SPEC 8.11: a cold sandbox on its own internal network, reachable only by the
    egress proxy. Capped by a crash-safe Redis semaphore, because every run creates
    a Docker network and Docker has a limited pool of subnets."""
    if svc.networks is None:
        raise SandboxError("allowlist_unavailable", "allowlist mode is not configured")
    t0 = time.monotonic()
    member = str(run.id)
    ttl_ms = (run.timeout_s + limits.WATCHDOG_GRACE_S + 300) * 1000
    deadline = t0 + ALLOWLIST_WAIT_S
    limit = svc.settings.allowlist_max_concurrent
    while not await svc.scripts.semaphore_acquire(keys.ALLOWLIST_SEMAPHORE, limit, member, ttl_ms):
        if time.monotonic() > deadline:
            raise SandboxError("allowlist_capacity", "too many allowlist runs at once")
        await asyncio.sleep(0.5)
    net: str | None = None
    try:
        rn = await svc.networks.create(run.id, svc.worker_id)
        net = rn.name
        spec = default_spec(
            svc.runtime.name,
            svc.settings.sandbox_image,
            memory_mb=run.memory_mb,
            cpus=float(run.cpus),
            pids=run.pids,
            network="allowlist",
            network_name=net,
            env=proxy_env(f"http://{rn.proxy_ip}:{svc.settings.proxy_port}"),
            labels={
                "saferun.kind": "run",
                "saferun.worker": svc.worker_id,
                "saferun.run_id": str(run.id),
                "saferun.created_at": str(int(time.time())),
            },
        )
        h = await svc.runtime.create(spec)
    except BaseException:
        if net is not None:
            await svc.networks.remove(net)
        await svc.scripts.semaphore_release(keys.ALLOWLIST_SEMAPHORE, member)
        raise
    return _Sandbox(h, "cold", _ms_since(t0), 0, single_use=True, network=net)


async def _teardown(svc: Services, run: Run, sb: _Sandbox) -> None:
    """Destroy a single-use sandbox, then its allowlist network (in that order: a
    network with a container still attached cannot be removed)."""
    if sb.single_use:
        await svc.runtime.destroy(sb.handle)
    if sb.network is not None:
        await _release_network(svc, run, sb.network)


async def _release_network(svc: Services, run: Run, net: str) -> None:
    """After the sandbox is gone: disconnect the proxy, remove the network, free the slot."""
    if svc.networks is not None:
        await svc.networks.remove(net)
    try:
        await svc.scripts.semaphore_release(keys.ALLOWLIST_SEMAPHORE, str(run.id))
    except Exception as exc:  # the entry expires on its own
        log.warning("allowlist_slot_release_failed", error=str(exc))


async def _get_sandbox(svc: Services, run: Run) -> _Sandbox:
    """SPEC 8.8 step 1: session sandbox -> warm pool -> cold create."""
    if run.session_id is not None:
        return await _session_sandbox(svc, run)
    if run.network_mode == "allowlist":
        return await _allowlist_sandbox(svc, run)
    t0 = time.monotonic()
    if svc.pool is not None and is_default_profile(run):
        h = await svc.pool.acquire()
        if h is not None:
            return _Sandbox(h, "warm", _ms_since(t0), 0, single_use=True)
    h = await _create_cold(svc, run)
    return _Sandbox(h, "cold", _ms_since(t0), 0, single_use=True)


def _cancelled_outcome() -> RunOutcome:
    return RunOutcome(
        status="cancelled",
        error_reason=None,
        exit_code=None,
        stdout="",
        stderr="",
        truncated=False,
        exec_ms=0,
    )


def _ms_since(t0: float) -> int:
    return int((time.monotonic() - t0) * 1000)


async def execute_run(svc: Services, run_id: uuid.UUID) -> str | None:
    """Claim and execute ``run_id``. Returns the final status, or None if not claimed."""
    async with svc.db() as db:
        run = await repo.claim_run(db, run_id, svc.worker_id, svc.runtime.name)
        await db.commit()
    if run is None:
        log.info("run_not_claimed", run_id=str(run_id))  # duplicate delivery or cancelled
        return None
    if run.queue_wait_ms is not None:
        QUEUE_WAIT.observe(run.queue_wait_ms / 1000)

    bound = {"run_id": str(run_id), "worker_id": svc.worker_id}
    if run.session_id is not None:
        bound["session_id"] = str(run.session_id)
    with structlog.contextvars.bound_contextvars(**bound):
        log.info("run_started", attempt=run.attempt, runtime=svc.runtime.name)
        t_start = time.monotonic()
        livelog = LiveLog(svc.redis, run.id, svc.settings.run_log_ttl_seconds)
        cancel = asyncio.Event()
        watcher = asyncio.create_task(_watch_cancel(svc, run.id, cancel))
        sb: _Sandbox | None = None
        outcome: RunOutcome | None = None
        status, exit_code = "error", None
        released = False

        async def release() -> None:
            nonlocal released
            if not released:
                released = True
                await _release_admission(svc, run, outcome)

        try:
            inputs = await _load_inputs(svc, run.id)
            sb = await _get_sandbox(svc, run)
            SANDBOX_START.labels(runtime=svc.runtime.name, kind=sb.start_kind).observe(
                sb.start_ms / 1000
            )
            if cancel.is_set():
                # Cancelled while the sandbox was being prepared (a cold create
                # cannot be interrupted): do not start the code at all.
                outcome = _cancelled_outcome()
            else:
                ACTIVE_SANDBOXES.inc()
                try:
                    outcome = await run_code(
                        svc.runtime,
                        sb.handle,
                        code=run.code,
                        files=inputs,
                        timeout_s=run.timeout_s,
                        on_chunk=livelog.chunk,
                        cancel=cancel,
                        oom_baseline=sb.oom_baseline,
                    )
                finally:
                    ACTIVE_SANDBOXES.dec()
            exit_code = outcome.exit_code
            await release()
            status = await _record(svc, run, outcome, sb.start_kind, sb.start_ms)
        except SandboxError as exc:
            log.warning("run_platform_error", reason=exc.reason, error=str(exc))
            await release()
            status = await _record_error(svc, run, exc.reason)
        except Exception:
            log.exception("run_internal_error")
            await release()
            status = await _record_error(svc, run, "internal_error")
        finally:
            watcher.cancel()
            await release()  # no-op unless we got here some other way (e.g. cancelled)
            if status != "discarded":
                await _after_finish(svc, run, livelog, status, exit_code)
            # Cleanup last and in the background: the client already has its
            # result, and this worker slot can take the next run (ADR 0036).
            if sb is not None and (sb.single_use or sb.network is not None):
                svc.cleanup.submit(partial(_teardown, svc, run, sb), f"run {run.id}")
        start_kind = sb.start_kind if sb is not None else "none"
        if status != "discarded":
            RUNS_TOTAL.labels(
                status=status,
                runtime=svc.runtime.name,
                start_kind=start_kind,
                network=run.network_mode,
            ).inc()
            RUN_DURATION.labels(runtime=svc.runtime.name, start_kind=start_kind).observe(
                time.monotonic() - t_start
            )
            if outcome is not None and outcome.truncated:
                OUTPUT_TRUNCATED.inc()
        log.info("run_finished", status=status, start_kind=start_kind)
        return status


async def _release_admission(svc: Services, run: Run, outcome: RunOutcome | None) -> None:
    """Execution is over: free the key's concurrency slot and the session lock.

    This happens *before* the final status is written, so a client that reacts to
    the result immediately (next run on the same session, or with
    ``max_concurrent=1``) is never refused because of a run that has already ended.
    """
    try:
        await svc.scripts.release_slot(run.api_key_id, run.id)
    except Exception as exc:  # the reaper removes stale slots
        log.warning("release_slot_failed", error=str(exc))
    if run.session_id is not None:
        await _after_session_run(svc, run, outcome)


async def _after_finish(
    svc: Services, run: Run, livelog: LiveLog, status: str, exit_code: int | None
) -> None:
    """Redis side effects once the database holds the final state."""
    try:
        await livelog.end(status, exit_code)  # wakes WebSockets and wait=true callers
        await svc.redis.delete(keys.cancel_flag(run.id))
    except Exception as exc:
        log.warning("after_finish_failed", error=str(exc))


async def _after_session_run(svc: Services, run: Run, outcome: RunOutcome | None) -> None:
    """Keep the session usable, or end it if its sandbox was destroyed.

    Order matters: release the lock *before* re-reading the session status. A
    concurrent ``DELETE`` either sees the lock free and destroys the sandbox
    itself, or we see its ``closed`` status here and destroy it. Both may happen;
    destroying twice is harmless.
    """
    assert run.session_id is not None
    try:
        async with svc.db() as db:
            if outcome is not None and outcome.sandbox_gone:
                # The output cap, the watchdog or a cancel destroyed the container,
                # or it stopped on its own (gVisor: OOM or crash): the session is over.
                await repo.close_session(db, run.session_id, "error", outcome.error_reason)
            else:
                await repo.touch_session(db, run.session_id)
            await db.commit()
        await svc.scripts.release_lock(keys.session_lock(run.session_id), str(run.id))
        async with svc.db() as db:
            s = await repo.get_session(db, run.session_id)
        if s is not None and s.status != "active" and s.container_id:
            await svc.runtime.destroy_id(s.container_id)
    except Exception as exc:  # lock expires by itself; the reaper ends the session
        log.warning("after_session_run_failed", error=str(exc))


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
