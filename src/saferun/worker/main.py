"""The worker process: consume jobs, run sandboxes, recover from crashes (SPEC 8.5).

Background tasks inside one worker:

* **heartbeat**: ``SET saferun:worker:<id> EX 15`` every 5 s. Other workers read it
  to decide whether this worker is alive.
* **consumer**: ``XREADGROUP`` one job at a time, but only when one of the
  ``WORKER_CONCURRENCY`` slots is free (asyncio semaphore), so we never take work
  we cannot start immediately.
* **recovery**: every 30 s, ``XAUTOCLAIM`` jobs pending for too long and decide
  what to do based on the run's state and its owner's heartbeat.
* **pool**: keep ``POOL_TARGET_SIZE`` warm sandboxes ready (SPEC 8.9).
* **reaper**: every 30 s, if this worker wins the reaper lock, clean up orphans
  (SPEC 8.12).

Run with:  python -m saferun.worker
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import secrets
import signal
import socket
import uuid
from collections.abc import Awaitable, Callable, Coroutine
from typing import Any

from prometheus_client import start_http_server
from redis.asyncio import Redis

from saferun.config import Settings, get_settings
from saferun.db import repo
from saferun.db.session import make_engine, make_session_factory
from saferun.logging import configure_logging, get_logger
from saferun.queue import keys, streams
from saferun.queue.client import make_redis
from saferun.queue.lua import Scripts
from saferun.sandbox.classify import TERMINAL_STATUSES
from saferun.sandbox.docker_runtime import DockerRuntime
from saferun.sandbox.network import NetworkManager
from saferun.sandbox.pool import WarmPool
from saferun.storage.blobstore import LocalBlobStore
from saferun.worker.executor import Services, execute_run
from saferun.worker.livelog import publish_end
from saferun.worker.reaper import Reaper
from saferun.worker.sessions import handle_session_close, handle_session_create

log = get_logger(__name__)

HEARTBEAT_INTERVAL_S = 5
HEARTBEAT_TTL_S = 15
MAX_ATTEMPTS = 2  # a one-shot run may be retried once after a worker crash (ADR 0009)
SHUTDOWN_GRACE_S = 70  # max timeout (60 s) + watchdog grace + margin
CLEANUP_DRAIN_S = 10  # then queued sandbox teardowns; the reaper handles the rest

JobHandler = Callable[[Services, dict[str, str]], Awaitable[None]]


def make_worker_id() -> str:
    """hostname + pid + random suffix: unique even when containers reuse pids."""
    return f"{socket.gethostname()}-{os.getpid()}-{secrets.token_hex(2)}"


class Worker:
    """One worker process. ``extra_handlers`` lets later phases add job kinds."""

    def __init__(self, settings: Settings, svc: Services) -> None:
        self.settings = settings
        self.svc = svc
        self.worker_id = svc.worker_id
        self.redis = svc.redis
        self.stopping = asyncio.Event()
        self.slots = asyncio.Semaphore(settings.worker_concurrency)
        self.in_flight: dict[str, asyncio.Task[None]] = {}  # msg_id -> task
        self.handlers: dict[str, JobHandler] = {
            "session_create": handle_session_create,
            "session_close": handle_session_close,
        }
        self.background: list[Callable[[], Coroutine[Any, Any, None]]] = []
        self.reaper = Reaper(svc, svc.runtime)

    # ------------------------------------------------------------- heartbeat
    async def heartbeat_loop(self) -> None:
        while not self.stopping.is_set():
            try:
                await self.redis.set(keys.worker_heartbeat(self.worker_id), "1", ex=HEARTBEAT_TTL_S)
            except Exception as exc:
                log.warning("heartbeat_failed", error=str(exc))
            await self._sleep(HEARTBEAT_INTERVAL_S)

    async def is_alive(self, worker_id: str) -> bool:
        if worker_id == self.worker_id:
            return True
        return bool(await self.redis.exists(keys.worker_heartbeat(worker_id)))

    # --------------------------------------------------------------- consume
    async def consume_loop(self) -> None:
        while not self.stopping.is_set():
            await self.slots.acquire()
            if self.stopping.is_set():
                self.slots.release()
                break
            try:
                messages = await streams.read(self.redis, self.worker_id, block_ms=2000)
            except Exception as exc:
                self.slots.release()
                log.warning("queue_read_failed", error=str(exc))
                await self._sleep(1)
                continue
            if not messages:
                self.slots.release()
                continue
            for msg_id, fields in messages:
                self._spawn(msg_id, fields, slot_held=True)

    def _spawn(self, msg_id: str, fields: dict[str, str], *, slot_held: bool) -> None:
        task = asyncio.create_task(self._handle(msg_id, fields, slot_held))
        self.in_flight[msg_id] = task

    async def _handle(self, msg_id: str, fields: dict[str, str], slot_held: bool) -> None:
        if not slot_held:
            await self.slots.acquire()
        acked = False
        try:
            kind = fields.get("kind", "run")
            if kind == "run":
                await execute_run(self.svc, uuid.UUID(fields["run_id"]))
            elif kind in self.handlers:
                await self.handlers[kind](self.svc, fields)
            else:
                log.warning("unknown_job_kind", kind=kind)
            await streams.ack(self.redis, msg_id)
            acked = True
        except Exception:
            # Not acked: the job stays pending and recovery will look at it.
            log.exception("job_failed", msg_id=msg_id)
        finally:
            self.in_flight.pop(msg_id, None)
            self.slots.release()
            if not acked:
                log.info("job_left_pending", msg_id=msg_id)

    # -------------------------------------------------------------- recovery
    async def recovery_loop(self) -> None:
        while not self.stopping.is_set():
            await self._sleep(self.settings.recovery_interval_seconds)
            if self.stopping.is_set():
                break
            try:
                await self.recover_once()
            except Exception:
                log.exception("recovery_failed")

    async def recover_once(self) -> int:
        """Reclaim jobs pending too long. Returns how many were acted on."""
        claimed = await streams.autoclaim(
            self.redis, self.worker_id, self.settings.recovery_min_idle_ms
        )
        acted = 0
        for msg_id, fields in claimed:
            if msg_id in self.in_flight:
                continue  # our own job, still running
            if fields.get("kind", "run") != "run":
                # Session jobs are cheap and idempotent: just run them again.
                self._spawn(msg_id, fields, slot_held=False)
                acted += 1
                continue
            acted += await self._recover_run(msg_id, fields)
        return acted

    async def _recover_run(self, msg_id: str, fields: dict[str, str]) -> int:
        run_id = uuid.UUID(fields["run_id"])
        async with self.svc.db() as db:
            run = await repo.get_run(db, run_id)
        if run is None or run.status in TERMINAL_STATUSES:
            await streams.ack(self.redis, msg_id)  # finished; the ack was lost
            return 1
        if run.status == "queued":
            # Delivered to a worker that died before claiming it: just run it.
            log.info("recovery_run_queued", run_id=str(run_id))
            self._spawn(msg_id, fields, slot_held=False)
            return 1
        owner = run.worker_id or ""
        if owner != self.worker_id and await self.is_alive(owner):
            return 0  # still being worked on by a live worker
        # The owner is dead (or it is us and we lost track of it).
        if run.session_id is None and run.attempt < MAX_ATTEMPTS:
            async with self.svc.db() as db:
                ok = await repo.requeue_run(db, run_id, owner)
                await db.commit()
            if ok:
                log.warning("recovery_retry", run_id=str(run_id), dead_worker=owner)
                self._spawn(msg_id, fields, slot_held=False)
                return 1
        async with self.svc.db() as db:
            ok = await repo.fail_run(db, run_id, "worker_lost", from_statuses=("running",))
            await db.commit()
        if ok:
            log.warning("recovery_worker_lost", run_id=str(run_id), dead_worker=owner)
            await publish_end(
                self.redis, keys.run_log(run_id), "error", None, self.settings.run_log_ttl_seconds
            )
            await self.svc.scripts.release_slot(run.api_key_id, run_id)
            if run.session_id is not None:
                await self.svc.scripts.release_lock(keys.session_lock(run.session_id), str(run_id))
        await streams.ack(self.redis, msg_id)
        return 1

    # ---------------------------------------------------------------- reaper
    async def reaper_loop(self) -> None:
        """First pass right away: it removes pools left by workers that died."""
        while not self.stopping.is_set():
            try:
                await self.reaper.run_once()
            except Exception:
                log.exception("reaper_failed")
            await self._sleep(self.settings.reaper_interval_seconds)

    # ---------------------------------------------------------------- control
    async def _sleep(self, seconds: float) -> None:
        """Sleep, but wake up early when shutting down."""
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(self.stopping.wait(), timeout=seconds)

    def request_stop(self) -> None:
        if not self.stopping.is_set():
            log.info("worker_stopping")
            self.stopping.set()

    async def run(self) -> None:
        await streams.ensure_group(self.redis)
        loops: list[Callable[[], Coroutine[Any, Any, None]]] = [
            self.heartbeat_loop,
            self.consume_loop,
            self.recovery_loop,
            self.reaper_loop,
            *self.background,
        ]
        if self.svc.pool is not None:
            loops.append(self.svc.pool.run)
        tasks: list[asyncio.Task[None]] = [asyncio.create_task(fn()) for fn in loops]
        log.info("worker_started", concurrency=self.settings.worker_concurrency)
        await self.stopping.wait()
        # Finish in-flight runs (bounded), then stop the loops.
        if self.in_flight:
            log.info("worker_draining", in_flight=len(self.in_flight))
            await asyncio.wait(list(self.in_flight.values()), timeout=SHUTDOWN_GRACE_S)
        await self.svc.cleanup.drain(CLEANUP_DRAIN_S)  # finished runs' sandboxes
        if self.svc.pool is not None:
            await self.svc.pool.close()  # SPEC 8.9: destroy our idle sandboxes on SIGTERM
        for t in tasks:
            t.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        await self.redis.delete(keys.worker_heartbeat(self.worker_id))
        log.info("worker_stopped")


def build_services(settings: Settings, worker_id: str) -> tuple[Services, Any]:
    """Create clients and the executor's services. Returns (services, db engine)."""
    engine = make_engine(settings.database_url)
    redis: Redis = make_redis(settings.redis_url)
    runtime = DockerRuntime(settings.runtime)
    pool = None
    if settings.pool_target_size > 0:
        pool = WarmPool(
            runtime,
            settings.sandbox_image,
            worker_id,
            target=settings.pool_target_size,
            max_idle_s=settings.pool_max_idle_seconds,
        )
    svc = Services(
        settings=settings,
        db=make_session_factory(engine),
        runtime=runtime,
        blobs=LocalBlobStore(settings.blob_dir),
        worker_id=worker_id,
        redis=redis,
        scripts=Scripts(redis),
        pool=pool,
        networks=NetworkManager(runtime.client, settings.proxy_container),
    )
    return svc, engine


def start_metrics_server(port: int) -> Callable[[], None]:
    """Serve this worker's Prometheus registry on ``port`` (0 turns it off).

    prometheus-client runs a small HTTP server in a daemon thread, so it keeps
    answering even while the event loop is busy. The port is only reachable on the
    compose ``backend`` network (it is not published to the host); Prometheus finds
    every replica through Docker's DNS (deploy/prometheus.yml).
    """
    if port <= 0:
        return lambda: None
    # 0.0.0.0 inside the container: only the compose network can reach it.
    server, _thread = start_http_server(port, addr="0.0.0.0")
    log.info("metrics_server_started", port=port)
    return server.shutdown


async def amain() -> None:
    settings = get_settings()
    configure_logging(settings.log_level, settings.log_json)
    worker_id = make_worker_id()
    svc, engine = build_services(settings, worker_id)
    stop_metrics = start_metrics_server(settings.worker_metrics_port)
    worker = Worker(settings, svc)
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        try:
            loop.add_signal_handler(sig, worker.request_stop)
        except NotImplementedError:  # Windows event loops
            signal.signal(sig, lambda *_: worker.request_stop())
    try:
        await worker.run()
    finally:
        stop_metrics()
        await svc.redis.aclose()
        await engine.dispose()


def main() -> None:
    asyncio.run(amain())
