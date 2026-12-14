"""The reaper: periodic cleanup of everything a crash can leave behind (SPEC 8.12).

Runs every ``REAPER_INTERVAL_SECONDS`` in every worker, but only one worker does a
pass at a time: it must win the Redis lock ``saferun:reaper`` (``SET NX EX 25``).
The lock expires on its own, so a worker that dies mid-pass cannot block the
reaper forever, and it is released with compare-and-delete, so a slow worker
cannot release a lock that has meanwhile passed to someone else. A pass renews the
lock before every removal and stops if it lost it: under load one removal can take
seconds, and a pass that outlived its lock would otherwise run side by side with
another worker's pass (both removing the same containers).

What it cleans, and the rule for each:

* **Containers** labelled ``saferun=1``:
  - ``pool``: owner worker has no heartbeat, or older than the pool's max idle
    time plus a run's maximum duration (a pool sandbox can never legitimately be
    that old).
  - ``run``: owner worker has no heartbeat, or its run finished more than
    ``TEARDOWN_GRACE_S`` ago (the owner removes it in the background, ADR 0036;
    the reaper only steps in if that is stuck), or it is older than the longest
    possible run.
  - ``session``: its session is no longer ``starting``/``active`` (closed, expired,
    error, missing) and no run holds the session lock; or the session is active
    but points to a different container (a duplicate from a retried create job).
  - Containers younger than ``MIN_AGE_S`` are skipped: their worker may still be
    registering them.
* **Sessions** past ``expires_at`` or idle longer than ``idle_timeout_s``: marked
  ``expired``, container destroyed. Sessions stuck in ``starting`` become ``error``.
* **Networks** ``saferun-run-*`` with no sandbox attached (only the proxy, or
  nothing) whose run finished more than ``TEARDOWN_GRACE_S`` ago, whose worker is
  dead, or that are older than any run can be: the proxy is disconnected and the
  network removed.
* **Concurrency slots** whose run is finished (ADR 0034). A slot whose run has no
  row yet is left alone on first sight: the API takes the slot *before* it
  commits the row, so the request may still be in flight. It is removed only if
  the row is still missing on this worker's next pass (the request died).
* **Queue consumers** of dead workers with nothing pending.
* Runs stuck in ``running`` are *not* handled here: queue recovery owns them (8.5).
"""

from __future__ import annotations

import time
import uuid
from datetime import UTC, datetime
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
# A finished run's container and network belong to its (live) worker's teardown
# queue for this long. Under heavy load that queue lags behind; removing the same
# container from two places only adds Docker work.
TEARDOWN_GRACE_S = 120
KINDS = ("container", "session", "network", "slot", "consumer")


class LockLost(Exception):
    """Another worker took the reaper lock while this pass was running."""


class Reaper:
    def __init__(self, svc: Services, runtime: DockerRuntime) -> None:
        self.svc = svc
        self.runtime = runtime
        self.r = svc.redis
        self._owner = ""
        self._slots_without_row: set[str] = set()  # seen on the previous pass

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
        self._owner = owner
        counts = dict.fromkeys(KINDS, 0)
        try:
            await self._expire_sessions(counts)
            await self._containers(counts)
            await self._networks(counts)
            await self._renew()
            counts["slot"] = await self._stale_slots()
            counts["consumer"] = await self._dead_consumers()
        except LockLost:
            log.warning("reaper_lock_lost", **counts)
        finally:
            await self.svc.scripts.release_lock(keys.REAPER_LOCK, owner)
        for kind, n in counts.items():
            if n:
                REAPER_CLEANED.labels(kind=kind).inc(n)
        if any(counts.values()):
            log.info("reaper_cleaned", **counts)
        return counts

    async def _renew(self) -> None:
        """Extend our lock before a removal; raise ``LockLost`` if it is not ours."""
        if not await self.svc.scripts.claim_lock(keys.REAPER_LOCK, self._owner, LOCK_TTL_S * 1000):
            raise LockLost

    # ------------------------------------------------------------ containers
    async def _containers(self, counts: dict[str, int]) -> None:
        now = time.time()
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
                await self._renew()
                log.info("reaper_destroy", container=str(c["Id"])[:12], kind=kind, reason=reason)
                await self.runtime.destroy_id(str(c["Id"]))
                counts["container"] += 1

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
        if run is None:
            return "run_missing"
        if run.status not in TERMINAL_STATUSES:
            return None
        if _seconds_since(run.finished_at) < TEARDOWN_GRACE_S:
            return None  # its worker's teardown queue will remove it
        return "run_finished"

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
    async def _networks(self, counts: dict[str, int]) -> None:
        nm = self.svc.networks
        if nm is None:
            return
        now = time.time()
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
            await self._renew()
            log.info("reaper_remove_network", network=net.get("Name"))
            await nm.remove(str(net.get("Name")))
            counts["network"] += 1

    async def _network_still_needed(self, labels: dict[str, str], age: float) -> bool:
        """A live run may sit between "network created" and "sandbox attached", and a
        just-finished run's worker removes its network after the container."""
        if age > RUN_CONTAINER_MAX_AGE_S:
            return False
        if not await self.is_alive(labels.get("saferun.worker", "")):
            return False
        run_id = _uuid(labels.get("saferun.run_id"))
        if run_id is None:
            return False
        async with self.svc.db() as db:
            run = await repo.get_run(db, run_id)
        if run is None:
            return False
        return (
            run.status not in TERMINAL_STATUSES
            or _seconds_since(run.finished_at) < TEARDOWN_GRACE_S
        )

    # -------------------------------------------------------------- sessions
    async def _expire_sessions(self, counts: dict[str, int]) -> None:
        async with self.svc.db() as db:
            expired = await repo.expire_due_sessions(db)
            stuck = await repo.fail_stuck_starting_sessions(db, SESSION_STARTING_MAX_S)
            await db.commit()
        # The rows are already ended; a container skipped here (lock lost) is
        # removed by a later pass under the "session" container rule.
        counts["session"] = len(expired) + len(stuck)
        for s in [*expired, *stuck]:
            log.info("session_ended_by_reaper", session_id=str(s.id), status=s.status)
            if s.container_id and not await self.r.exists(keys.session_lock(s.id)):
                await self._renew()
                await self.runtime.destroy_id(s.container_id)

    # ----------------------------------------------------------------- slots
    async def _stale_slots(self) -> int:
        removed = 0
        without_row: set[str] = set()
        async for key in self.r.scan_iter(match=keys.active_runs("*"), count=200):
            members: Any = await self.r.smembers(key)
            run_ids = [u for u in (_uuid(m) for m in members) if u is not None]
            if not run_ids:
                continue
            async with self.svc.db() as db:
                statuses = await repo.run_statuses(db, run_ids)
            stale: list[str] = []
            for u in run_ids:
                status = statuses.get(u)
                if status is None:
                    if str(u) in self._slots_without_row:
                        stale.append(str(u))  # missing on two passes: the request died
                    else:
                        without_row.add(str(u))  # maybe not committed yet
                elif status in TERMINAL_STATUSES:
                    stale.append(str(u))
            if stale:
                # Count what was really removed: the worker may have released some
                # of them between SMEMBERS and here.
                removed += int(await self.r.srem(key, *stale))
        self._slots_without_row = without_row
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


def _seconds_since(when: datetime | None) -> float:
    """Seconds since ``when``; infinite if unknown (treated as long ago)."""
    if when is None:
        return float("inf")
    return (datetime.now(UTC) - when).total_seconds()


def _uuid(value: Any) -> uuid.UUID | None:
    try:
        return uuid.UUID(str(value))
    except (ValueError, TypeError):
        return None
