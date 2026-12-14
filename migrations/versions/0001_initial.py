"""Initial schema (SPEC 8.3 + ADR 0031 additions).

Revision ID: 0001_initial
Revises:
Create Date: 2026-12-14
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0001_initial"
down_revision: str | None = None
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

RUN_STATUSES = (
    "queued", "running", "succeeded", "failed", "timed_out", "killed", "error", "cancelled",
)


def upgrade() -> None:
    run_status = postgresql.ENUM(*RUN_STATUSES, name="run_status")
    run_status.create(op.get_bind(), checkfirst=True)
    now = sa.text("now()")

    op.create_table(
        "api_keys",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("name", sa.Text, nullable=False),
        sa.Column("key_prefix", sa.Text, nullable=False),
        sa.Column("key_hash", sa.Text, nullable=False, unique=True),
        sa.Column("rate_per_minute", sa.Integer, nullable=False, server_default="30"),
        sa.Column("max_concurrent", sa.Integer, nullable=False, server_default="4"),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=now),
        sa.Column("revoked_at", sa.DateTime(timezone=True)),
    )

    op.create_table(
        "sessions",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("api_key_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("api_keys.id"), nullable=False),
        sa.Column("container_id", sa.Text),
        sa.Column("runtime", sa.Text, nullable=False),
        sa.Column("status", sa.Text, nullable=False),
        sa.Column("idle_timeout_s", sa.Integer, nullable=False),
        sa.Column("memory_mb", sa.Integer, nullable=False),
        sa.Column("cpus", sa.Numeric(4, 2), nullable=False),
        sa.Column("pids", sa.Integer, nullable=False),
        sa.Column("error_reason", sa.Text),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=now),
        sa.Column("last_used_at", sa.DateTime(timezone=True), nullable=False, server_default=now),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("closed_at", sa.DateTime(timezone=True)),
    )
    op.create_index("sessions_status_idx", "sessions", ["status"])

    op.create_table(
        "runs",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("api_key_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("api_keys.id"), nullable=False),
        sa.Column("session_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("sessions.id")),
        sa.Column("idempotency_key", sa.Text),
        sa.Column(
            "status",
            postgresql.ENUM(*RUN_STATUSES, name="run_status", create_type=False),
            nullable=False,
            server_default="queued",
        ),
        sa.Column("language", sa.Text, nullable=False, server_default="python"),
        sa.Column("code", sa.Text, nullable=False),
        sa.Column("code_sha256", sa.Text, nullable=False),
        sa.Column("timeout_s", sa.Integer, nullable=False),
        sa.Column("memory_mb", sa.Integer, nullable=False),
        sa.Column("cpus", sa.Numeric(4, 2), nullable=False),
        sa.Column("pids", sa.Integer, nullable=False, server_default="64"),
        sa.Column("network_mode", sa.Text, nullable=False, server_default="none"),
        sa.Column("runtime", sa.Text, nullable=False),
        sa.Column("start_kind", sa.Text),
        sa.Column("exit_code", sa.Integer),
        sa.Column("stdout", sa.Text),
        sa.Column("stderr", sa.Text),
        sa.Column("output_truncated", sa.Boolean, nullable=False, server_default="false"),
        sa.Column("error_reason", sa.Text),
        sa.Column("attempt", sa.Integer, nullable=False, server_default="0"),
        sa.Column("worker_id", sa.Text),
        sa.Column("queue_wait_ms", sa.Integer),
        sa.Column("sandbox_start_ms", sa.Integer),
        sa.Column("exec_ms", sa.Integer),
        sa.Column("total_ms", sa.Integer),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=now),
        sa.Column("started_at", sa.DateTime(timezone=True)),
        sa.Column("finished_at", sa.DateTime(timezone=True)),
        sa.UniqueConstraint("api_key_id", "idempotency_key", name="runs_api_key_idempotency_key"),
    )
    op.create_index("runs_status_idx", "runs", ["status"])
    op.create_index("runs_key_created_idx", "runs", ["api_key_id", sa.text("created_at DESC")])

    op.create_table(
        "run_files",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column(
            "run_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("runs.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("direction", sa.Text, nullable=False),
        sa.Column("path", sa.Text, nullable=False),
        sa.Column("size_bytes", sa.BigInteger, nullable=False),
        sa.Column("sha256", sa.Text, nullable=False),
        sa.Column("blob_key", sa.Text, nullable=False),
    )
    op.create_index("run_files_run_idx", "run_files", ["run_id", "direction"])


def downgrade() -> None:
    op.drop_table("run_files")
    op.drop_table("runs")
    op.drop_table("sessions")
    op.drop_table("api_keys")
    postgresql.ENUM(name="run_status").drop(op.get_bind(), checkfirst=True)
