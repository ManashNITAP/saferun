"""Warm pool of pre-started, idle sandboxes (SPEC 8.9, ADR 0011).

Creating a container is the slow part of a run (seconds on Docker Desktop). The
pool creates default-profile sandboxes *ahead of time*, so a run only has to take
one: a pop from a queue plus a quick "is it still running?" check.

Rules that keep it safe:

* **Single-use.** A sandbox leaves the pool when acquired and is destroyed after
  its run. It never comes back, so nothing written by one run (files, processes,
  /tmp) can be seen by the next (attack 17).
* **Default profile only.** Pool sandboxes have the default limits and no
  network. Runs with other limits or with network get a cold sandbox.
* **Bounded.** At most ``target`` idle sandboxes, at most ``max_parallel_creates``
  being created at once, and none older than ``max_idle_s`` (recycled), so a
  stale or broken sandbox cannot sit there forever.
"""

from __future__ import annotations

import asyncio
import contextlib
import time
from collections import deque

from saferun.logging import get_logger
from saferun.metrics import POOL_HITS, POOL_MISSES, POOL_SIZE
from saferun.sandbox import default_spec
from saferun.sandbox.runtime import SandboxHandle, SandboxRuntime, SandboxSpec

log = get_logger(__name__)

REFILL_CHECK_S = 5.0  # how often the pool re-checks age and size without a wake-up
CREATE_FAILURE_BACKOFF_S = 3.0


class WarmPool:
    """One worker's pool. ``run()`` is the background task that keeps it full."""

    def __init__(
        self,
        runtime: SandboxRuntime,
        image: str,
        worker_id: str,
        *,
        target: int,
        max_idle_s: int,
        max_parallel_creates: int = 2,
    ) -> None:
        self.runtime = runtime
        self.image = image
        self.worker_id = worker_id
        self.target = max(0, target)
        self.max_idle_s = max_idle_s
        self._idle: deque[SandboxHandle] = deque()
        self._creating = 0
        self._create_slots = asyncio.Semaphore(max(1, max_parallel_creates))
        self._wake = asyncio.Event()
        self._closed = False
        self._tasks: set[asyncio.Task[None]] = set()

    # ------------------------------------------------------------- public API
    def size(self) -> int:
        return len(self._idle)

    def spec(self) -> SandboxSpec:
        return default_spec(
            self.runtime.name,
            self.image,
            labels={
                "saferun.kind": "pool",
                "saferun.worker": self.worker_id,
                "saferun.created_at": str(int(time.time())),
            },
        )

    async def acquire(self) -> SandboxHandle | None:
        """Take the oldest idle sandbox that is still running, or None (pool miss)."""
        while self._idle:
            h = self._idle.popleft()
            self._changed()
            if await self.runtime.is_running(h):
                POOL_HITS.inc()
                return h
            log.warning("pool_sandbox_dead", container=h.id[:12])
            await self.runtime.destroy(h)
        POOL_MISSES.inc()
        self._wake.set()
        return None

    async def run(self) -> None:
        """Keep ``target`` idle sandboxes; recycle old ones. Runs until ``close()``."""
        while not self._closed:
            await self._recycle_old()
            self._top_up()
            self._wake.clear()
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self._wake.wait(), timeout=REFILL_CHECK_S)

    async def close(self) -> None:
        """Stop refilling, let in-flight creates finish, destroy every idle sandbox."""
        self._closed = True
        self._wake.set()
        if self._tasks:
            # Not cancelled: a create cancelled half-way could leave a container
            # behind. Each one sees ``_closed`` and destroys what it made.
            await asyncio.gather(*list(self._tasks), return_exceptions=True)
        handles = list(self._idle)
        self._idle.clear()
        POOL_SIZE.set(0)
        await asyncio.gather(*(self.runtime.destroy(h) for h in handles), return_exceptions=True)
        log.info("pool_closed", destroyed=len(handles))

    # -------------------------------------------------------------- internals
    def _changed(self) -> None:
        POOL_SIZE.set(len(self._idle))
        self._wake.set()

    def _top_up(self) -> None:
        missing = self.target - len(self._idle) - self._creating
        for _ in range(max(0, missing)):
            self._creating += 1
            task = asyncio.create_task(self._create_one())
            self._tasks.add(task)
            task.add_done_callback(self._tasks.discard)

    async def _create_one(self) -> None:
        try:
            async with self._create_slots:
                if self._closed:
                    return
                h = await self.runtime.create(self.spec())
            if self._closed:
                await self.runtime.destroy(h)
                return
            self._idle.append(h)
            POOL_SIZE.set(len(self._idle))
        except Exception as exc:
            log.warning("pool_create_failed", error=str(exc))
            await asyncio.sleep(CREATE_FAILURE_BACKOFF_S)  # no hot loop if Docker is down
        finally:
            self._creating -= 1

    async def _recycle_old(self) -> None:
        now = time.time()
        old = [h for h in self._idle if now - h.created_at > self.max_idle_s]
        if not old:
            return
        self._idle = deque(h for h in self._idle if h not in old)
        POOL_SIZE.set(len(self._idle))
        log.info("pool_recycle", count=len(old))
        await asyncio.gather(*(self.runtime.destroy(h) for h in old), return_exceptions=True)
