"""``WS /v1/runs/{run_id}/stream``: live output with replay (SPEC 8.14, ADR 0030).

Messages sent to the client::

    {"type": "stdout" | "stderr", "data": "..."}
    {"type": "end", "status": "succeeded", "exit_code": 0}

Authentication (ADR 0030): either an ``Authorization: Bearer <key>`` header (any
non-browser client), or, as the first message within 5 s,
``{"type": "auth", "token": "<key>"}`` (browsers cannot set headers on
WebSockets). Keys are never accepted in the URL, because URLs end up in access
logs, proxy logs and browser history.
"""

from __future__ import annotations

import asyncio
import contextlib
import uuid
from typing import Any

from fastapi import APIRouter, WebSocket, WebSocketDisconnect

from saferun.api.auth import parse_bearer, resolve_api_key
from saferun.api.auth_cache import KeyInfo
from saferun.api.state import ApiState
from saferun.db import repo
from saferun.db.models import Run
from saferun.queue import keys
from saferun.sandbox.classify import TERMINAL_STATUSES

router = APIRouter(tags=["runs"])

AUTH_TIMEOUT_S = 5.0
CLOSE_UNAUTHORIZED = 4401
CLOSE_NOT_FOUND = 4404


async def _authenticate(ws: WebSocket, state: ApiState) -> KeyInfo | None:
    raw = parse_bearer(ws.headers.get("authorization"))
    if raw is None:
        try:
            msg: Any = await asyncio.wait_for(ws.receive_json(), timeout=AUTH_TIMEOUT_S)
        except Exception:  # timeout, bad JSON, disconnect
            return None
        if isinstance(msg, dict) and msg.get("type") == "auth":
            raw = str(msg.get("token") or "")
    return await resolve_api_key(state, raw) if raw else None


async def _send_from_db(ws: WebSocket, run: Run) -> None:
    """The live log expired (old run): send the stored output instead."""
    if run.stdout:
        await ws.send_json({"type": "stdout", "data": run.stdout})
    if run.stderr:
        await ws.send_json({"type": "stderr", "data": run.stderr})
    await ws.send_json({"type": "end", "status": run.status, "exit_code": run.exit_code})


@router.websocket("/v1/runs/{run_id}/stream")
async def stream_run(ws: WebSocket, run_id: uuid.UUID) -> None:
    state: ApiState = ws.app.state.saferun
    await ws.accept()
    key = await _authenticate(ws, state)
    if key is None:
        await ws.close(code=CLOSE_UNAUTHORIZED, reason="unauthorized")
        return
    async with state.db() as db:
        run = await repo.get_run(db, run_id)
    if run is None or run.api_key_id != key.id:
        await ws.close(code=CLOSE_NOT_FOUND, reason="run not found")
        return

    log_key = keys.run_log(run_id)
    disconnected = asyncio.Event()

    async def watch_client() -> None:
        # We only send; reading tells us when the client goes away.
        try:
            while True:
                msg = await ws.receive()
                if msg["type"] == "websocket.disconnect":
                    break
        except Exception:  # noqa: S110 - any receive error means the client is gone
            pass
        finally:
            disconnected.set()

    watcher = asyncio.create_task(watch_client())
    last_id = "0-0"  # replay from the very beginning
    try:
        while not disconnected.is_set():
            resp: Any = await state.redis.xread({log_key: last_id}, block=2000, count=200)
            if not resp:
                async with state.db() as db:
                    current = await repo.get_run(db, run_id)
                if (
                    current is not None
                    and current.status in TERMINAL_STATUSES
                    and not await state.redis.exists(log_key)
                ):
                    await _send_from_db(ws, current)
                    return
                continue
            for _stream, entries in resp:
                for entry_id, fields in entries:
                    last_id = str(entry_id)
                    if fields.get("type") == "end":
                        code = fields.get("exit_code") or ""
                        await ws.send_json(
                            {
                                "type": "end",
                                "status": fields.get("status"),
                                "exit_code": int(code) if code.lstrip("-").isdigit() else None,
                            }
                        )
                        return
                    await ws.send_json({"type": fields.get("type"), "data": fields.get("data", "")})
    except (WebSocketDisconnect, RuntimeError):
        pass
    finally:
        watcher.cancel()
        with contextlib.suppress(Exception):
            await ws.close()
