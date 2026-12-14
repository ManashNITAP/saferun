"""Objects the API creates at start-up and shares between requests."""

from __future__ import annotations

from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from typing import Any

from fastapi import Request
from redis.asyncio import Redis
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from saferun.api.auth_cache import AuthCache
from saferun.config import Settings
from saferun.queue.lua import Scripts
from saferun.storage.blobstore import BlobStore


@dataclass
class ApiState:
    settings: Settings
    engine: AsyncEngine
    db: async_sessionmaker[AsyncSession]
    blobs: BlobStore
    auth_cache: AuthCache
    redis: Redis
    scripts: Scripts
    extras: dict[str, Any] = field(default_factory=dict)


def get_state(request: Request) -> ApiState:
    state: ApiState = request.app.state.saferun
    return state


async def get_db(request: Request) -> AsyncIterator[AsyncSession]:
    """One database session per request."""
    async with get_state(request).db() as session:
        yield session
