"""Operational endpoints: liveness, readiness, Prometheus metrics."""

from __future__ import annotations

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse, Response
from prometheus_client import CONTENT_TYPE_LATEST, generate_latest
from sqlalchemy import text

from saferun.api.state import get_state

router = APIRouter(tags=["ops"])


@router.get("/healthz", summary="Process is alive")
async def healthz() -> dict[str, str]:
    return {"status": "ok"}


@router.get("/readyz", summary="Dependencies reachable")
async def readyz(request: Request) -> JSONResponse:
    """200 only if Postgres and Redis answer."""
    state = get_state(request)
    checks: dict[str, str] = {}
    try:
        async with state.db() as db:
            await db.execute(text("SELECT 1"))
        checks["postgres"] = "ok"
    except Exception as exc:
        checks["postgres"] = f"error: {type(exc).__name__}"
    try:
        await state.redis.ping()
        checks["redis"] = "ok"
    except Exception as exc:
        checks["redis"] = f"error: {type(exc).__name__}"
    ready = all(v == "ok" for v in checks.values())
    return JSONResponse(
        {"status": "ready" if ready else "not_ready", "checks": checks}, 200 if ready else 503
    )


@router.get("/metrics", summary="Prometheus metrics", include_in_schema=False)
async def metrics() -> Response:
    """This process's metrics in the Prometheus text format (SPEC 8.15).

    No auth, like ``/healthz``: the labels carry no run ids, keys or code, and the
    port is bound to 127.0.0.1 by compose. Put it behind a firewall or a token if
    the API is ever exposed beyond the host (docs/THREAT_MODEL.md).
    """
    return Response(generate_latest(), media_type=CONTENT_TYPE_LATEST)
