"""saferun.client against a fake HTTP transport (no server needed)."""

from __future__ import annotations

import base64
import json
from typing import Any

import httpx
import pytest

from saferun import client as client_mod
from saferun.client import SafeRunClient, SafeRunError

RUN_ID = "11111111-2222-3333-4444-555555555555"


def finished(**extra: Any) -> dict[str, Any]:
    return {"run_id": RUN_ID, "status": "succeeded", "stdout": "2\n", "output_files": [], **extra}


def make(handler: Any) -> SafeRunClient:
    return SafeRunClient("http://api", "sk_test", transport=httpx.MockTransport(handler))


@pytest.fixture(autouse=True)
def fast_sleep(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    slept: list[float] = []

    async def fake_sleep(s: float) -> None:
        slept.append(s)

    monkeypatch.setattr(client_mod.asyncio, "sleep", fake_sleep)
    return slept


async def test_run_sends_code_files_and_auth() -> None:
    seen: dict[str, Any] = {}

    def handler(req: httpx.Request) -> httpx.Response:
        seen["auth"] = req.headers["Authorization"]
        seen["body"] = json.loads(req.content)
        return httpx.Response(200, json=finished())

    async with make(handler) as sr:
        run = await sr.run("print(1+1)", files={"a.csv": b"x,y\n"}, timeout_s=5)
    assert run["stdout"] == "2\n"
    assert seen["auth"] == "Bearer sk_test"
    body = seen["body"]
    assert body["code"] == "print(1+1)" and body["wait"] is True and body["timeout_s"] == 5
    assert body["files"] == [{"path": "a.csv", "content_b64": base64.b64encode(b"x,y\n").decode()}]
    assert "session_id" not in body


async def test_session_runs_do_not_send_network_or_limits() -> None:
    """The API rejects network and limits for session runs (fixed at creation)."""
    bodies: list[dict[str, Any]] = []

    def handler(req: httpx.Request) -> httpx.Response:
        bodies.append(json.loads(req.content))
        return httpx.Response(200, json=finished())

    async with make(handler) as sr:
        await sr.run("x = 1", session_id="s-1")
        await sr.run("x = 1", network="allowlist")
    assert bodies[0]["session_id"] == "s-1" and "network" not in bodies[0]
    assert bodies[1]["network"] == "allowlist" and "session_id" not in bodies[1]


async def test_error_details_are_kept() -> None:
    def handler(req: httpx.Request) -> httpx.Response:
        err = {
            "code": "validation_error",
            "message": "Request validation failed",
            "details": {"errors": [{"loc": ["body", "network"], "msg": "fixed"}]},
        }
        return httpx.Response(400, json={"error": err})

    async with make(handler) as sr:
        with pytest.raises(SafeRunError) as info:
            await sr.run("x", session_id="s")
    assert info.value.details and "network" in str(info.value)


async def test_run_polls_when_server_returns_202() -> None:
    calls = {"get": 0}

    def handler(req: httpx.Request) -> httpx.Response:
        if req.method == "POST":
            return httpx.Response(202, json={"run_id": RUN_ID, "status": "queued"})
        calls["get"] += 1
        status = "running" if calls["get"] < 3 else "succeeded"
        return httpx.Response(200, json=finished(status=status))

    async with make(handler) as sr:
        run = await sr.run("print(1)")
    assert run["status"] == "succeeded" and calls["get"] == 3


async def test_429_is_retried_with_retry_after(fast_sleep: list[float]) -> None:
    attempts = {"n": 0}

    def handler(req: httpx.Request) -> httpx.Response:
        attempts["n"] += 1
        if attempts["n"] < 3:
            err = {"error": {"code": "rate_limited", "message": "slow down", "details": {}}}
            return httpx.Response(429, json=err, headers={"Retry-After": "2"})
        return httpx.Response(200, json=finished())

    async with make(handler) as sr:
        await sr.run("print(1)")
    assert attempts["n"] == 3 and fast_sleep == [2.0, 2.0]


async def test_429_gives_up_after_max_retries() -> None:
    def handler(req: httpx.Request) -> httpx.Response:
        err = {"error": {"code": "concurrency_limited", "message": "busy", "details": {}}}
        return httpx.Response(429, json=err, headers={"Retry-After": "1"})

    async with make(handler) as sr:
        with pytest.raises(SafeRunError) as info:
            await sr.run("print(1)")
    assert info.value.status == 429 and info.value.code == "concurrency_limited"


async def test_error_body_is_parsed_and_non_json_errors_survive() -> None:
    def handler(req: httpx.Request) -> httpx.Response:
        if req.url.path.endswith("/files/x.png"):
            return httpx.Response(502, text="<html>bad gateway</html>")
        return httpx.Response(
            404, json={"error": {"code": "not_found", "message": "Run not found", "details": {}}}
        )

    async with make(handler) as sr:
        with pytest.raises(SafeRunError, match="404 not_found: Run not found"):
            await sr.get_run(RUN_ID)
        with pytest.raises(SafeRunError) as info:
            await sr.get_file(RUN_ID, "x.png")
    assert info.value.status == 502 and info.value.code == "http_error"


async def test_session_create_waits_until_active() -> None:
    gets = {"n": 0}

    def handler(req: httpx.Request) -> httpx.Response:
        if req.method == "POST":
            return httpx.Response(202, json={"session_id": "s1", "status": "starting"})
        gets["n"] += 1
        return httpx.Response(
            200, json={"session_id": "s1", "status": "active" if gets["n"] > 1 else "starting"}
        )

    async with make(handler) as sr:
        s = await sr.create_session(idle_timeout_s=60)
    assert s["status"] == "active" and gets["n"] == 2


async def test_file_paths_are_url_quoted() -> None:
    seen: list[str] = []

    def handler(req: httpx.Request) -> httpx.Response:
        seen.append(req.url.raw_path.decode())
        return httpx.Response(200, content=b"data")

    async with make(handler) as sr:
        assert await sr.get_file(RUN_ID, "sub dir/a b.txt") == b"data"
    assert seen == [f"/v1/runs/{RUN_ID}/files/sub%20dir/a%20b.txt"]


def test_api_key_is_required() -> None:
    with pytest.raises(ValueError, match="API key"):
        SafeRunClient("http://api", "")
