"""Worker-side session jobs: ``session_create`` and ``session_close`` (ADR 0029).

Both are idempotent, so queue recovery can simply run them again after a crash:

* create: does nothing unless the row is still ``starting``; activation is a
  conditional update, and a container made for a session that was closed (or
  activated by someone else) meanwhile is destroyed again;
* close: destroying an already-gone container is a no-op.
"""

from __future__ import annotations

import uuid

from saferun.db import repo
from saferun.logging import get_logger
from saferun.queue import keys
from saferun.sandbox.runtime import SandboxError
from saferun.sandbox.sessions import session_spec
from saferun.worker.executor import Services

log = get_logger(__name__)


async def handle_session_create(svc: Services, fields: dict[str, str]) -> None:
    session_id = uuid.UUID(fields["session_id"])
    async with svc.db() as db:
        s = await repo.get_session(db, session_id)
    if s is None or s.status != "starting":
        return
    spec = session_spec(
        svc.runtime.name,
        svc.settings.sandbox_image,
        session_id=str(session_id),
        worker_id=svc.worker_id,
        memory_mb=s.memory_mb,
        cpus=float(s.cpus),
        pids=s.pids,
    )
    try:
        h = await svc.runtime.create(spec)
    except SandboxError as exc:
        log.warning("session_create_failed", session_id=str(session_id), reason=exc.reason)
        async with svc.db() as db:
            await repo.fail_starting_session(db, session_id, exc.reason)
            await db.commit()
        return
    async with svc.db() as db:
        activated = await repo.activate_session(db, session_id, h.id)
        await db.commit()
    if activated:
        log.info("session_active", session_id=str(session_id), container=h.id[:12])
    else:
        log.info("session_create_discarded", session_id=str(session_id))
        await svc.runtime.destroy(h)


async def handle_session_close(svc: Services, fields: dict[str, str]) -> None:
    session_id = uuid.UUID(fields["session_id"])
    async with svc.db() as db:
        s = await repo.get_session(db, session_id)
    if s is None or s.status in ("starting", "active") or not s.container_id:
        return
    if await svc.redis.exists(keys.session_lock(session_id)):
        return  # a run is still executing; its worker destroys the sandbox afterwards
    await svc.runtime.destroy_id(s.container_id)
    log.info("session_sandbox_destroyed", session_id=str(session_id))
