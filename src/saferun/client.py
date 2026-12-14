"""A small async client for the SafeRun HTTP API.

Used by the MCP server (``mcp_server/``) and the demo agent (``agent_demo/``). It
only speaks HTTP to the API, like any other customer: it never touches Docker.

    async with SafeRunClient.from_env() as sr:
        run = await sr.run("print(1 + 1)")
        print(run["status"], run["stdout"])
"""

from __future__ import annotations

import asyncio
import base64
import os
import time
from collections.abc import Mapping
from types import TracebackType
from typing import Any, Self
from urllib.parse import quote

import httpx

from saferun.sandbox.classify import TERMINAL_STATUSES

DEFAULT_API_URL = "http://127.0.0.1:8000"
# 429s are retried this many times, waiting Retry-After (capped) in between.
MAX_RETRIES_429 = 3
MAX_RETRY_WAIT_S = 5.0
POLL_INTERVAL_S = 0.25


class SafeRunError(Exception):
    """The API answered with an error (``{"error": {"code", "message"}}``)."""

    def __init__(self, status: int, code: str, message: str, details: Any = None) -> None:
        text = f"{status} {code}: {message}"
        if details:
            text += f" ({str(details)[:300]})"
        super().__init__(text)
        self.status = status
        self.code = code
        self.message = message
        self.details = details


class SafeRunClient:
    def __init__(
        self,
        base_url: str,
        api_key: str,
        *,
        timeout_s: float = 120.0,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        if not api_key:
            raise ValueError("an API key is required (SAFERUN_API_KEY)")
        self._http = httpx.AsyncClient(
            base_url=base_url.rstrip("/"),
            headers={"Authorization": f"Bearer {api_key}"},
            timeout=timeout_s,
            transport=transport,
        )

    @classmethod
    def from_env(cls) -> SafeRunClient:
        """``SAFERUN_API_URL`` (default http://127.0.0.1:8000) and ``SAFERUN_API_KEY``."""
        return cls(
            os.environ.get("SAFERUN_API_URL", DEFAULT_API_URL),
            os.environ.get("SAFERUN_API_KEY", ""),
        )

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        await self.aclose()

    async def aclose(self) -> None:
        await self._http.aclose()

    # --- runs ------------------------------------------------------------------------

    async def run(
        self,
        code: str,
        *,
        files: Mapping[str, bytes] | None = None,
        timeout_s: int = 10,
        network: str = "none",
        session_id: str | None = None,
        **limits: Any,
    ) -> dict[str, Any]:
        """Run ``code`` and return the finished run (status, stdout, stderr, files).

        ``files`` land next to ``main.py`` in ``/workspace``. ``limits`` are passed
        through (``memory_mb``, ``cpus``, ``pids``). A session's limits and network
        are fixed when it is created, so they are not sent with ``session_id``.
        """
        body: dict[str, Any] = {"code": code, "timeout_s": timeout_s, "wait": True, **limits}
        if session_id is None:
            body["network"] = network
        if files:
            body["files"] = [
                {"path": p, "content_b64": base64.b64encode(c).decode()} for p, c in files.items()
            ]
        if session_id:
            body["session_id"] = session_id
        data = await self._request("POST", "/v1/runs", json=body)
        if data["status"] in TERMINAL_STATUSES:
            return data
        # 202: still queued or running after the server-side wait.
        return await self.wait(str(data["run_id"]), timeout_s=timeout_s + 120)

    async def get_run(self, run_id: str) -> dict[str, Any]:
        return await self._request("GET", f"/v1/runs/{quote(run_id)}")

    async def wait(self, run_id: str, *, timeout_s: float = 180) -> dict[str, Any]:
        deadline = time.monotonic() + timeout_s
        while True:
            data = await self.get_run(run_id)
            if data["status"] in TERMINAL_STATUSES or time.monotonic() > deadline:
                return data
            await asyncio.sleep(POLL_INTERVAL_S)

    async def get_file(self, run_id: str, path: str) -> bytes:
        """Download an output file (a path from the run's ``output_files``)."""
        resp = await self._send("GET", f"/v1/runs/{quote(run_id)}/files/{quote(path)}")
        return resp.content

    async def cancel(self, run_id: str) -> dict[str, Any]:
        return await self._request("POST", f"/v1/runs/{quote(run_id)}/cancel")

    # --- sessions --------------------------------------------------------------------

    async def create_session(self, *, idle_timeout_s: int = 600, **limits: Any) -> dict[str, Any]:
        """Create a session and wait until it is ``active`` (or fails)."""
        data = await self._request(
            "POST", "/v1/sessions", json={"idle_timeout_s": idle_timeout_s, **limits}
        )
        deadline = time.monotonic() + 90
        while data["status"] == "starting" and time.monotonic() < deadline:
            await asyncio.sleep(0.5)
            data = await self.get_session(str(data["session_id"]))
        return data

    async def get_session(self, session_id: str) -> dict[str, Any]:
        return await self._request("GET", f"/v1/sessions/{quote(session_id)}")

    async def close_session(self, session_id: str) -> dict[str, Any]:
        return await self._request("DELETE", f"/v1/sessions/{quote(session_id)}")

    # --- plumbing --------------------------------------------------------------------

    async def _request(self, method: str, url: str, **kwargs: Any) -> dict[str, Any]:
        data: dict[str, Any] = (await self._send(method, url, **kwargs)).json()
        return data

    async def _send(self, method: str, url: str, **kwargs: Any) -> httpx.Response:
        for attempt in range(MAX_RETRIES_429 + 1):
            resp = await self._http.request(method, url, **kwargs)
            if resp.status_code == 429 and attempt < MAX_RETRIES_429:
                await asyncio.sleep(_retry_after(resp))
                continue
            if resp.status_code >= 400:
                raise _error(resp)
            return resp
        raise AssertionError("unreachable")  # pragma: no cover


def _retry_after(resp: httpx.Response) -> float:
    try:
        return min(MAX_RETRY_WAIT_S, max(0.1, float(resp.headers.get("Retry-After", "1"))))
    except ValueError:
        return 1.0


def _error(resp: httpx.Response) -> SafeRunError:
    try:
        err = resp.json()["error"]
        return SafeRunError(
            resp.status_code, str(err["code"]), str(err["message"]), err.get("details")
        )
    except (ValueError, KeyError, TypeError):
        return SafeRunError(resp.status_code, "http_error", resp.text[:200])
