"""Request/response models for ``/v1/sessions`` (SPEC 8.4, 8.10)."""

from __future__ import annotations

import uuid
from datetime import datetime

from pydantic import BaseModel, ConfigDict, Field, field_validator

from saferun import limits


class SessionCreate(BaseModel):
    """Body of ``POST /v1/sessions``. Limits are fixed for the session's lifetime."""

    model_config = ConfigDict(
        extra="forbid",
        json_schema_extra={"example": {"idle_timeout_s": 600, "memory_mb": 512, "cpus": 1}},
    )

    idle_timeout_s: int = Field(
        limits.SESSION_IDLE_S_DEFAULT, ge=limits.SESSION_IDLE_S_MIN, le=limits.SESSION_IDLE_S_MAX
    )
    memory_mb: int = Field(
        limits.MEMORY_MB_DEFAULT, ge=limits.MEMORY_MB_MIN, le=limits.MEMORY_MB_MAX
    )
    cpus: float = Field(limits.CPUS_DEFAULT, ge=limits.CPUS_MIN, le=limits.CPUS_MAX)
    pids: int = Field(limits.PIDS_DEFAULT, ge=limits.PIDS_MIN, le=limits.PIDS_MAX)

    @field_validator("cpus")
    @classmethod
    def _round_cpus(cls, v: float) -> float:
        return round(v, 2)


class SessionOut(BaseModel):
    session_id: uuid.UUID
    status: str  # starting | active | closed | expired | error
    error_reason: str | None
    runtime: str
    idle_timeout_s: int
    memory_mb: int
    cpus: float
    pids: int
    created_at: datetime
    last_used_at: datetime
    expires_at: datetime
    closed_at: datetime | None
