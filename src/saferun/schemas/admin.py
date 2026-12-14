"""Admin request/response models."""

from __future__ import annotations

import uuid
from datetime import datetime

from pydantic import BaseModel, ConfigDict, Field


class ApiKeyCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1, max_length=100)
    rate_per_minute: int = Field(30, ge=1, le=100_000)
    max_concurrent: int = Field(4, ge=1, le=1_000)


class ApiKeyCreated(BaseModel):
    """The raw ``key`` appears here once and is never retrievable again."""

    id: uuid.UUID
    name: str
    key: str
    key_prefix: str
    rate_per_minute: int
    max_concurrent: int
    created_at: datetime


class ApiKeyRevoked(BaseModel):
    id: uuid.UUID
    revoked: bool
