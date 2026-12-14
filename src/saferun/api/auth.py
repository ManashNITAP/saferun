"""Authentication dependencies: API keys for clients, a token for admins."""

from __future__ import annotations

import structlog
from fastapi import Depends, Header, Request

from saferun.api.auth_cache import KeyInfo
from saferun.api.errors import ApiError
from saferun.api.state import get_state
from saferun.db import repo
from saferun.security import hash_api_key, tokens_equal

_UNAUTHORIZED = {"WWW-Authenticate": "Bearer"}
DEFAULT_ADMIN_TOKEN = "change-me"  # noqa: S105 - the placeholder we refuse to accept


async def resolve_api_key(request: Request, raw_key: str) -> KeyInfo | None:
    """Look up a raw key (cache first, then Postgres)."""
    state = get_state(request)
    key_hash = hash_api_key(raw_key)
    info = state.auth_cache.get(key_hash)
    if info is not None:
        return info
    async with state.db() as db:
        row = await repo.get_active_api_key_by_hash(db, key_hash)
    if row is None:
        return None
    info = KeyInfo(
        id=row.id,
        name=row.name,
        prefix=row.key_prefix,
        rate_per_minute=row.rate_per_minute,
        max_concurrent=row.max_concurrent,
    )
    state.auth_cache.put(key_hash, info)
    return info


def parse_bearer(authorization: str | None) -> str | None:
    """Extract the token from ``Authorization: Bearer <token>``."""
    if not authorization:
        return None
    scheme, _, token = authorization.partition(" ")
    if scheme.lower() != "bearer" or not token.strip():
        return None
    return token.strip()


async def require_api_key(
    request: Request, authorization: str | None = Header(default=None)
) -> KeyInfo:
    """FastAPI dependency: the caller's API key, or 401."""
    raw = parse_bearer(authorization)
    if raw is None:
        raise ApiError(401, "unauthorized", "Missing bearer API key", headers=_UNAUTHORIZED)
    info = await resolve_api_key(request, raw)
    if info is None:
        raise ApiError(401, "unauthorized", "Invalid or revoked API key", headers=_UNAUTHORIZED)
    structlog.contextvars.bind_contextvars(api_key_prefix=info.prefix)
    return info


async def require_admin(request: Request, x_admin_token: str | None = Header(default=None)) -> None:
    """FastAPI dependency for admin endpoints (``X-Admin-Token`` header)."""
    expected = get_state(request).settings.admin_token
    if not expected or expected == DEFAULT_ADMIN_TOKEN:
        raise ApiError(
            503,
            "admin_disabled",
            "Admin API disabled: set SAFERUN_ADMIN_TOKEN to a random secret",
        )
    if not x_admin_token or not tokens_equal(x_admin_token, expected):
        raise ApiError(401, "unauthorized", "Invalid admin token")


ApiKeyDep = Depends(require_api_key)
AdminDep = Depends(require_admin)
