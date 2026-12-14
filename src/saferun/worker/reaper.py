"""The reaper: periodic cleanup of everything a crash can leave behind (SPEC 8.12).

Runs every ``REAPER_INTERVAL_SECONDS`` in every worker, but only one worker does a
pass at a time: it must win the Redis lock ``saferun:reaper`` (``SET NX EX 25``).
The lock expires on its own, so a worker that dies mid-pass cannot block the
reaper forever, and it is released with compare-and-delete, so a slow worker
cannot release a lock that has meanwhile passed to someone else.

What it cleans, and the rule for each:

* **Containers** labelled ``saferun=1``:
  - ``pool``: owner worker has no heartbeat, or older than the pool's max idle
    time plus a run's maximum duration (a pool sandbox can never legitimately be
    that old).
  - ``run``: owner worker has no heartbeat, or its run is already finished, or it
    is older than the longest possible run.
  - ``session``: its session is no longer ``starting``/``active`` (closed, expired,
    error, missing) and no run holds the session lock; or the session is active
    but points to a different container (a duplicate from a retried create job).
  - Containers younger than ``MIN_AGE_S`` are skipped: their worker may still be
    registering them.
* **Sessions** past ``expires_at`` or idle longer than ``idle_timeout_s``: marked
  ``expired``, container destroyed. Sessions stuck in ``starting`` become ``error``.
* **Networks** ``saferun-run-*`` with no sandbox attached (only the proxy, or
  nothing) whose run is finished, whose worker is dead, or that are older than any
  run can be: the proxy is disconnected and the network removed.
* **Concurrency slots** whose run is finished (ADR 0034).
* **Queue consumers** of dead workers with nothing pending.
* Runs stuck in ``running`` are *not* handled here: queue recovery owns them (8.5).
"""

from __future__ import annotations

import time
import uuid
from typing import Any

from saferun import limits
from saferun.db import repo
from saferun.logging import get_logger
from saferun.metrics import REAPER_CLEANED
from saferun.queue import keys
from saferun.sandbox.classify import TERMINAL_STATUSES
from saferun.sandbox.docker_runtime import DockerRuntime
from saferun.worker.executor import Services

log = get_logger(__name__)

LOCK_TTL_S = 25
MIN_AGE_S = 30
# Longest a one-shot run's container can legitimately live: create + max timeout +
# watchdog grace + output collection, with a generous margin.
RUN_CONTAINER_MAX_AGE_S = limits.TIMEOUT_S_MAX + limits.WATCHDOG_GRACE_S + 240
SESSION_STARTING_MAX_S = 120


class Reaper:
    def __init__(self, svc: Services, runtime: DockerRuntime) -> None:
        self.svc = svc
        self.runtime = runtime
        self.r = svc.redis

    async def is_alive(self, worker_id: str) -> bool:
        if not worker_id:
            return False
        if worker_id == self.svc.worker_id:
            return True
        return bool(await self.r.exists(keys.worker_heartbeat(worker_id)))

    async def run_once(self) -> dict[str, int] | None:
        """One pass if we win the lock. Returns counts per kind, or None if skipped."""
        owner = f"{self.svc.worker_id}:{uuid.uuid4().hex[:8]}"
        if not await self.r.set(keys.REAPER_LOCK, owner, nx=True, ex=LOCK_TTL_S):
            return None
        counts = {"container": 0, "session": 0, "network": 0, "slot": 0, "consumer": 0}
        try:
            counts["session"] = await self._expire_sessions()
            counts["container"] = await self._containers()
            counts["network"] = await self._networks()
            counts["slot"] = await self._stale_slots()
            counts["consumer"] = await self._dead_consumers()
        finally:
            await self.svc.scripts.release_lock(keys.REAPER_LOCK, owner)
        for kind, n in counts.items():
            if n:
                REAPER_CLEANED.labels(kind=kind).inc(n)
        if any(counts.values()):
            log.info("reaper_cleaned", **counts)
        return counts

    # ------------------------------------------------------------ containers
    async def _containers(self) -> int:
        now = time.time()
        cleaned = 0
        pool_max_age = self.svc.settings.pool_max_idle_seconds + RUN_CONTAINER_MAX_AGE_S
        for c in await self.runtime.list_sandboxes():
            labels: dict[str, str] = c.get("Labels") or {}
            kind = labels.get("saferun.kind", "")
            age = now - float(c.get("Created") or now)
            if age < MIN_AGE_S:
                continue
            reason: str | None = None
            if kind == "pool":
                if not await self.is_alive(labels.get("saferun.worker", "")):
                    reason = "pool_owner_dead"
                elif age > pool_max_age:
                    reason = "pool_too_old"
            elif kind == "run":
                reason = await self._run_container_reason(labels, age)
            elif kind == "session":
                reason = await self._session_container_reason(labels, str(c["Id"]))
            # other kinds (e.g. "test") belong to the test suite: never touched here
            if reason is not None:
                log.info("reaper_destroy", container=str(c["Id"])[:12], kind=kind, reason=reason)
                await self.runtime.destroy_id(str(c["Id"]))
                cleaned += 1
        return cleaned

    async def _run_container_reason(self, labels: dict[str, str], age: float) -> str | None:
        if not await self.is_alive(labels.get("saferun.worker", "")):
            return "run_owner_dead"
        if age > RUN_CONTAINER_MAX_AGE_S:
            return "run_too_old"
        run_id = _uuid(labels.get("saferun.run_id"))
        if run_id is None:
            return "run_label_missing"
        async with self.svc.db() as db:
            run = await repo.get_run(db, run_id)
        if run is None or run.status in TERMINAL_STATUSES:
            return "run_finished"
        return None

    async def _session_container_reason(
        self, labels: dict[str, str], container_id: str
    ) -> str | None:
        session_id = _uuid(labels.get("saferun.session_id"))
        if session_id is None:
            return "session_label_missing"
        async with self.svc.db() as db:
            s = await repo.get_session(db, session_id)
        if s is not None and s.status == "starting":
            return None  # its worker may be about to activate it
        if s is not None and s.status == "active":
            # A retried create job can leave a second container: keep only the
            # one the session row points to.
            return None if s.container_id == container_id else "session_duplicate"
        if await self.r.exists(keys.session_lock(session_id)):
            return None  # a run is finishing in it; that run's worker destroys it
        return "session_closed"

    # -------------------------------------------------------------- networks
    async def _networks(self) -> int:
        nm = self.svc.networks
        if nm is None:
            return 0
        now = time.time()
        cleaned = 0
        proxy = self.svc.settings.proxy_container
        for net in await nm.list_run_networks():
            labels: dict[str, str] = net.get("Labels") or {}
            age = now - float(labels.get("saferun.created_at") or now)
            if age < MIN_AGE_S:
                continue
            attached = (net.get("Containers") or {}).values()
            if any(c.get("Name") != proxy for c in attached):
                continue  # a sandbox is still on it: the container rules go first
            if await self._network_still_needed(labels, age):
                continue
            log.info("reaper_remove_network", network=net.get("Name"))
            await nm.remove(str(net.get("Name")))
            cleaned += 1
        return cleaned

    async def _network_still_needed(self, labels: dict[str, str], age: float) -> bool:
        """A live run may sit between "network created" and "sandbox attached"."""
        if age > RUN_CONTAINER_MAX_AGE_S:
            return False
        if not await self.is_alive(labels.get("saferun.worker", "")):
            return False
        run_id = _uuid(labels.get("saferun.run_id"))
        if run_id is None:
            return False
        async with self.svc.db() as db:
            run = await repo.get_run(db, run_id)
        return run is not None and run.status not in TERMINAL_STATUSES

    # -------------------------------------------------------------- sessions
    async def _expire_sessions(self) -> int:
        async with self.svc.db() as db:
            expired = await repo.expire_due_sessions(db)
            stuck = await repo.fail_stuck_starting_sessions(db, SESSION_STARTING_MAX_S)
            await db.commit()
        for s in [*expired, *stuck]:
            log.info("session_ended_by_reaper", session_id=str(s.id), status=s.status)
            if s.container_id and not await self.r.exists(keys.session_lock(s.id)):
                await self.runtime.destroy_id(s.container_id)
        return len(expired) + len(stuck)

    # ----------------------------------------------------------------- slots
    async def _stale_slots(self) -> int:
        removed = 0
        async for key in self.r.scan_iter(match=keys.active_runs("*"), count=200):
            members: Any = await self.r.smembers(key)
            run_ids = [u for u in (_uuid(m) for m in members) if u is not None]
            if not run_ids:
                continue
            async with self.svc.db() as db:
                live = await repo.unfinished_run_ids(db, run_ids)
            stale = [str(u) for u in run_ids if u not in live]
            if stale:
                await self.r.srem(key, *stale)
                removed += len(stale)
        return removed

    # ------------------------------------------------------------- consumers
    async def _dead_consumers(self) -> int:
        removed = 0
        try:
            consumers: Any = await self.r.xinfo_consumers(keys.RUNS_STREAM, keys.GROUP)
        except Exception:
            return 0
        for c in consumers:
            name = str(c.get("name", ""))
            if int(c.get("pending", 0)) == 0 and not await self.is_alive(name):
                await self.r.xgroup_delconsumer(keys.RUNS_STREAM, keys.GROUP, name)
                removed += 1
        return removed


def _uuid(value: Any) -> uuid.UUID | None:
    try:
        return uuid.UUID(str(value))
    except (ValueError, TypeError):
        return None
