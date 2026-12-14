"""Admin endpoints (``X-Admin-Token``): create and revoke API keys."""

from __future__ import annotations

import uuid

from fastapi import APIRouter, Request

from saferun.api.auth import AdminDep
from saferun.api.errors import ApiError
from saferun.api.state import get_state
from saferun.db import repo
from saferun.schemas.admin import ApiKeyCreate, ApiKeyCreated, ApiKeyRevoked

router = APIRouter(prefix="/v1/admin", tags=["admin"], dependencies=[AdminDep])


@router.post(
    "/api-keys", status_code=201, response_model=ApiKeyCreated, summary="Create an API key"
)
async def create_key(body: ApiKeyCreate, request: Request) -> ApiKeyCreated:
    """Returns the full key **once**; only its SHA-256 is stored."""
    async with get_state(request).db() as db:
        row, raw = await repo.create_api_key(
            db, body.name, rate_per_minute=body.rate_per_minute, max_concurrent=body.max_concurrent
        )
        await db.commit()
    return ApiKeyCreated(
        id=row.id,
        name=row.name,
        key=raw,
        key_prefix=row.key_prefix,
        rate_per_minute=row.rate_per_minute,
        max_concurrent=row.max_concurrent,
        created_at=row.created_at,
    )


@router.post("/api-keys/{key_id}/revoke", response_model=ApiKeyRevoked, summary="Revoke an API key")
async def revoke_key(key_id: uuid.UUID, request: Request) -> ApiKeyRevoked:
    """Takes effect within the auth cache TTL (30 s) in every API process."""
    state = get_state(request)
    async with state.db() as db:
        ok = await repo.revoke_api_key(db, key_id)
        await db.commit()
    if not ok:
        raise ApiError(404, "not_found", "API key not found or already revoked")
    state.auth_cache.clear()  # immediate in this process
    return ApiKeyRevoked(id=key_id, revoked=True)
