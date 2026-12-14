"""Repository functions: every SQL statement SafeRun runs lives here.

State changes that can race (two workers, a cancel arriving mid-run) are written as
*conditional updates*: ``UPDATE ... WHERE status = 'queued' RETURNING ...``. The
database applies it atomically, so exactly one caller wins and the others get no
row back. That is what makes duplicate queue deliveries harmless (ADR 0009).
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from datetime import datetime
from typing import Any

from sqlalchemy import Integer, cast, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from saferun.db.models import ApiKey, Run, RunFile
from saferun.security import display_prefix, generate_api_key, hash_api_key

# --------------------------------------------------------------------- api keys


async def create_api_key(
    db: AsyncSession, name: str, *, rate_per_minute: int = 30, max_concurrent: int = 4
) -> tuple[ApiKey, str]:
    """Create a key. Returns the row and the raw key (shown to the user once)."""
    raw = generate_api_key()
    row = ApiKey(
        name=name,
        key_prefix=display_prefix(raw),
        key_hash=hash_api_key(raw),
        rate_per_minute=rate_per_minute,
        max_concurrent=max_concurrent,
    )
    db.add(row)
    await db.flush()
    await db.refresh(row)
    return row, raw


async def get_active_api_key_by_hash(db: AsyncSession, key_hash: str) -> ApiKey | None:
    """Look up a non-revoked key by its SHA-256."""
    stmt = select(ApiKey).where(ApiKey.key_hash == key_hash, ApiKey.revoked_at.is_(None))
    return (await db.execute(stmt)).scalar_one_or_none()


async def revoke_api_key(db: AsyncSession, key_id: uuid.UUID) -> bool:
    """Revoke a key; True if it existed and was active."""
    stmt = (
        update(ApiKey)
        .where(ApiKey.id == key_id, ApiKey.revoked_at.is_(None))
        .values(revoked_at=func.now())
        .returning(ApiKey.id)
    )
    return (await db.execute(stmt)).scalar_one_or_none() is not None


# ------------------------------------------------------------------------- runs

# Milliseconds since the run was created, computed by the database clock (one clock
# for every component, so timings never go negative because of clock skew).
_MS_SINCE_CREATED = cast(func.extract("epoch", func.now() - Run.created_at) * 1000, Integer)


async def get_run(db: AsyncSession, run_id: uuid.UUID) -> Run | None:
    """Fetch a run by id (callers check ownership)."""
    return await db.get(Run, run_id, populate_existing=True)


async def get_run_by_idempotency_key(
    db: AsyncSession, api_key_id: uuid.UUID, idempotency_key: str
) -> Run | None:
    """The run previously created with this Idempotency-Key, if any."""
    stmt = select(Run).where(Run.api_key_id == api_key_id, Run.idempotency_key == idempotency_key)
    return (await db.execute(stmt)).scalar_one_or_none()


async def list_run_files(db: AsyncSession, run_id: uuid.UUID, direction: str) -> Sequence[RunFile]:
    """Input (``in``) or output (``out``) files of a run, sorted by path."""
    stmt = (
        select(RunFile)
        .where(RunFile.run_id == run_id, RunFile.direction == direction)
        .order_by(RunFile.path)
    )
    return (await db.execute(stmt)).scalars().all()


async def get_output_file(db: AsyncSession, run_id: uuid.UUID, path: str) -> RunFile | None:
    """One output file of a run by its relative path."""
    stmt = select(RunFile).where(
        RunFile.run_id == run_id, RunFile.direction == "out", RunFile.path == path
    )
    return (await db.execute(stmt)).scalars().first()


async def claim_run(
    db: AsyncSession, run_id: uuid.UUID, worker_id: str, runtime: str
) -> Run | None:
    """Move a run from ``queued`` to ``running`` for this worker, atomically.

    Returns None when someone else already claimed it (duplicate delivery), or it
    was cancelled meanwhile.
    """
    stmt = (
        update(Run)
        .where(Run.id == run_id, Run.status == "queued")
        .values(
            status="running",
            attempt=Run.attempt + 1,
            worker_id=worker_id,
            runtime=runtime,  # the runtime actually used, set by the worker
            started_at=func.now(),
            queue_wait_ms=_MS_SINCE_CREATED,
        )
        .returning(Run)
    )
    return (await db.execute(stmt)).scalar_one_or_none()


async def finish_run(
    db: AsyncSession, run_id: uuid.UUID, worker_id: str, **values: Any
) -> datetime | None:
    """Record the final state of a run this worker owns.

    The ``worker_id`` condition stops a worker that was presumed dead (and whose
    run was handed to someone else) from overwriting the newer result.
    Returns ``finished_at`` or None if the update did not apply.
    """
    stmt = (
        update(Run)
        .where(Run.id == run_id, Run.status == "running", Run.worker_id == worker_id)
        .values(finished_at=func.now(), total_ms=_MS_SINCE_CREATED, **values)
        .returning(Run.finished_at)
    )
    return (await db.execute(stmt)).scalar_one_or_none()


async def cancel_queued_run(db: AsyncSession, run_id: uuid.UUID) -> bool:
    """Cancel a run that has not started yet."""
    stmt = (
        update(Run)
        .where(Run.id == run_id, Run.status == "queued")
        .values(status="cancelled", finished_at=func.now(), total_ms=_MS_SINCE_CREATED)
        .returning(Run.id)
    )
    return (await db.execute(stmt)).scalar_one_or_none() is not None


async def fail_run(
    db: AsyncSession, run_id: uuid.UUID, reason: str, *, from_statuses: tuple[str, ...]
) -> bool:
    """Mark a run ``error`` (platform fault) if it is still in one of ``from_statuses``."""
    stmt = (
        update(Run)
        .where(Run.id == run_id, Run.status.in_(from_statuses))
        .values(
            status="error",
            error_reason=reason,
            finished_at=func.now(),
            total_ms=_MS_SINCE_CREATED,
        )
        .returning(Run.id)
    )
    return (await db.execute(stmt)).scalar_one_or_none() is not None


async def requeue_run(db: AsyncSession, run_id: uuid.UUID, dead_worker_id: str) -> bool:
    """Put a run whose worker died back to ``queued`` (recovery, ADR 0009)."""
    stmt = (
        update(Run)
        .where(Run.id == run_id, Run.status == "running", Run.worker_id == dead_worker_id)
        .values(status="queued", worker_id=None, started_at=None)
        .returning(Run.id)
    )
    return (await db.execute(stmt)).scalar_one_or_none() is not None


async def add_run_file(
    db: AsyncSession,
    *,
    run_id: uuid.UUID,
    direction: str,
    path: str,
    size_bytes: int,
    sha256: str,
    blob_key: str,
) -> None:
    """Record metadata for a stored input/output file."""
    db.add(
        RunFile(
            run_id=run_id,
            direction=direction,
            path=path,
            size_bytes=size_bytes,
            sha256=sha256,
            blob_key=blob_key,
        )
    )
