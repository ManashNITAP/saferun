"""SQLAlchemy models for SPEC 8.3 (plus the small additions in ADR 0031).

PostgreSQL is the *source of truth*: the queue only carries a run id (ADR 0007),
and every component reads the latest state from these tables.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from decimal import Decimal

from sqlalchemy import (
    BigInteger,
    Boolean,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    Numeric,
    Text,
    UniqueConstraint,
    func,
)
from sqlalchemy.dialects.postgresql import ENUM, UUID
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

RUN_STATUSES = (
    "queued",  # waiting in the queue
    "running",  # executing
    "succeeded",  # exit code 0
    "failed",  # user code exited non-zero (the user's error, not ours)
    "timed_out",  # hit the timeout
    "killed",  # stopped for a resource reason (OOM, output cap)
    "error",  # platform error (our fault): see error_reason
    "cancelled",
)
# create_type=False: the migration creates the enum type explicitly.
run_status = ENUM(*RUN_STATUSES, name="run_status", create_type=False)

SESSION_STATUSES = ("starting", "active", "closed", "expired", "error")


class Base(DeclarativeBase):
    """Declarative base for all SafeRun tables."""


class ApiKey(Base):
    """A client credential. Only the SHA-256 of the key is stored (ADR 0017)."""

    __tablename__ = "api_keys"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    name: Mapped[str] = mapped_column(Text)
    key_prefix: Mapped[str] = mapped_column(Text)
    key_hash: Mapped[str] = mapped_column(Text, unique=True)
    rate_per_minute: Mapped[int] = mapped_column(Integer, server_default="30")
    max_concurrent: Mapped[int] = mapped_column(Integer, server_default="4")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class SandboxSession(Base):
    """A long-lived sandbox that keeps files between runs (like a notebook)."""

    __tablename__ = "sessions"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    api_key_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("api_keys.id"))
    container_id: Mapped[str | None] = mapped_column(Text)
    runtime: Mapped[str] = mapped_column(Text)
    status: Mapped[str] = mapped_column(Text)  # starting|active|closed|expired|error
    idle_timeout_s: Mapped[int] = mapped_column(Integer)
    memory_mb: Mapped[int] = mapped_column(Integer)
    cpus: Mapped[Decimal] = mapped_column(Numeric(4, 2))
    pids: Mapped[int] = mapped_column(Integer)
    error_reason: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    last_used_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    closed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    __table_args__ = (Index("sessions_status_idx", "status"),)


class Run(Base):
    """One execution request and its result."""

    __tablename__ = "runs"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    api_key_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("api_keys.id"))
    session_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("sessions.id"))
    idempotency_key: Mapped[str | None] = mapped_column(Text)
    status: Mapped[str] = mapped_column(run_status, server_default="queued")
    language: Mapped[str] = mapped_column(Text, server_default="python")
    code: Mapped[str] = mapped_column(Text)  # kept for audit; size-capped by validation
    code_sha256: Mapped[str] = mapped_column(Text)
    timeout_s: Mapped[int] = mapped_column(Integer)
    memory_mb: Mapped[int] = mapped_column(Integer)
    cpus: Mapped[Decimal] = mapped_column(Numeric(4, 2))
    pids: Mapped[int] = mapped_column(Integer, server_default="64")
    network_mode: Mapped[str] = mapped_column(Text, server_default="none")
    runtime: Mapped[str] = mapped_column(Text)
    start_kind: Mapped[str | None] = mapped_column(Text)  # warm | cold | session
    exit_code: Mapped[int | None] = mapped_column(Integer)
    stdout: Mapped[str | None] = mapped_column(Text)
    stderr: Mapped[str | None] = mapped_column(Text)
    output_truncated: Mapped[bool] = mapped_column(Boolean, server_default="false")
    error_reason: Mapped[str | None] = mapped_column(Text)
    attempt: Mapped[int] = mapped_column(Integer, server_default="0")
    worker_id: Mapped[str | None] = mapped_column(Text)
    queue_wait_ms: Mapped[int | None] = mapped_column(Integer)
    sandbox_start_ms: Mapped[int | None] = mapped_column(Integer)
    exec_ms: Mapped[int | None] = mapped_column(Integer)
    total_ms: Mapped[int | None] = mapped_column(Integer)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    __table_args__ = (
        UniqueConstraint("api_key_id", "idempotency_key", name="runs_api_key_idempotency_key"),
        Index("runs_status_idx", "status"),
        Index("runs_key_created_idx", "api_key_id", created_at.desc()),
    )


class RunFile(Base):
    """Metadata of an input or output file; the bytes live in the blob store."""

    __tablename__ = "run_files"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    run_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("runs.id", ondelete="CASCADE"))
    direction: Mapped[str] = mapped_column(Text)  # in | out
    path: Mapped[str] = mapped_column(Text)  # relative, validated
    size_bytes: Mapped[int] = mapped_column(BigInteger)
    sha256: Mapped[str] = mapped_column(Text)
    blob_key: Mapped[str] = mapped_column(Text)

    __table_args__ = (Index("run_files_run_idx", "run_id", "direction"),)
