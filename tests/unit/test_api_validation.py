"""API validation, auth and size limits, without a database (dependencies overridden)."""

from __future__ import annotations

import base64
import uuid
from collections.abc import AsyncIterator
from typing import Any, cast

import httpx
import pytest
from fastapi import FastAPI

from saferun.api.auth import require_api_key
from saferun.api.auth_cache import AuthCache, KeyInfo
from saferun.api.state import ApiState
from saferun.config import Settings

KEY = KeyInfo(id=uuid.uuid4(), name="t", prefix="sr_test", rate_per_minute=30, max_concurrent=4)


def _app(admin_token: str = "change-me") -> FastAPI:
    from saferun.api.app import create_app

    settings = Settings(_env_file=None, admin_token=admin_token, log_json=False)
    app = create_app(settings)
    # No lifespan: install a state whose database is never reached in these tests.
    app.state.saferun = ApiState(
        settings=settings,
        engine=cast(Any, None),
        db=cast(Any, None),
        blobs=cast(Any, None),
        auth_cache=AuthCache(30),
        redis=cast(Any, None),
        scripts=cast(Any, None),
    )
    return app


@pytest.fixture
async def client() -> AsyncIterator[httpx.AsyncClient]:
    app = _app()
    app.dependency_overrides[require_api_key] = lambda: KEY
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
        yield c


def b64(data: bytes) -> str:
    return base64.b64encode(data).decode()


async def test_missing_auth_is_401_in_error_format() -> None:
    transport = httpx.ASGITransport(app=_app())
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
        r = await c.post("/v1/runs", json={"code": "print(1)"})
    assert r.status_code == 401
    assert r.json()["error"]["code"] == "unauthorized"
    assert r.headers["www-authenticate"] == "Bearer"


@pytest.mark.parametrize(
    ("patch", "fragment"),
    [
        ({"files": [{"path": "../../etc/x", "content_b64": b64(b"x")}]}, "'..'"),  # attack 20
        ({"files": [{"path": "/etc/x", "content_b64": b64(b"x")}]}, "absolute"),
        ({"files": [{"path": "a\\b", "content_b64": b64(b"x")}]}, "backslash"),
        ({"files": [{"path": "main.py", "content_b64": b64(b"x")}]}, "reserved"),
        ({"files": [{"path": "a.txt", "content_b64": "%%%not-base64"}]}, "base64"),
        ({"files": [{"path": "a.txt", "content_b64": b64(b"1")}] * 2}, "duplicate"),
        ({"files": [{"path": f"f{i}", "content_b64": b64(b"1")} for i in range(21)]}, "at most 20"),
        ({"timeout_s": 61}, "less than or equal to 60"),
        ({"timeout_s": 0}, "greater than or equal to 1"),
        ({"memory_mb": 2048}, "less than or equal to 1024"),
        ({"cpus": 4}, "less than or equal to 2"),
        ({"pids": 1000}, "less than or equal to 256"),
        ({"network": "host"}, "'none' or 'allowlist'"),
        ({"language": "bash"}, "'python'"),
        ({"code": ""}, "at least 1 character"),
        ({"code": "x" * (200 * 1024 + 1)}, "larger than 200 KB"),
        ({"code": "print(1)\x00"}, "NUL"),
        ({"surprise": True}, "Extra inputs"),
        ({"session_id": str(uuid.uuid4()), "memory_mb": 512}, "fixed when the session"),
    ],
)
async def test_validation_errors_are_400(
    client: httpx.AsyncClient, patch: dict[str, Any], fragment: str
) -> None:
    body = {"code": "print(1)", **patch}
    r = await client.post("/v1/runs", json=body)
    assert r.status_code == 400, r.text
    err = r.json()["error"]
    assert err["code"] == "validation_error"
    assert fragment in r.text
    # The submitted input is never echoed back.
    assert "input" not in str(err["details"]["errors"][0].keys())


async def test_input_files_total_size_cap(client: httpx.AsyncClient) -> None:
    # 2 x 5.1 MB = 10.2 MB decoded (over the cap) but ~13.6 MB of JSON (under the
    # 15 MB body limit), so this reaches validation instead of the size middleware.
    part = b64(b"0" * int(5.1 * 1024 * 1024))
    files = [{"path": "a", "content_b64": part}, {"path": "b", "content_b64": part}]
    r = await client.post("/v1/runs", json={"code": "print(1)", "files": files})
    assert r.status_code == 400
    assert "exceed 10 MB" in r.text


async def test_huge_body_rejected_with_413(client: httpx.AsyncClient) -> None:
    """Attack 21: a 50 MB upload is refused before it is parsed."""
    big = "A" * (50 * 1024 * 1024)
    r = await client.post(
        "/v1/runs",
        content=b'{"code":"print(1)","files":[{"path":"a","content_b64":"' + big.encode() + b'"}]}',
        headers={"content-type": "application/json"},
    )
    assert r.status_code == 413
    assert r.json()["error"]["code"] == "payload_too_large"


async def test_bad_idempotency_key(client: httpx.AsyncClient) -> None:
    r = await client.post(
        "/v1/runs", json={"code": "print(1)"}, headers={"Idempotency-Key": "x" * 129}
    )
    assert r.status_code == 400 and r.json()["error"]["code"] == "invalid_idempotency_key"


async def test_admin_disabled_with_default_token() -> None:
    transport = httpx.ASGITransport(app=_app("change-me"))
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
        r = await c.post(
            "/v1/admin/api-keys", json={"name": "x"}, headers={"X-Admin-Token": "change-me"}
        )
    assert r.status_code == 503 and r.json()["error"]["code"] == "admin_disabled"


async def test_admin_wrong_token() -> None:
    transport = httpx.ASGITransport(app=_app("s3cret-admin-token"))
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
        r = await c.post(
            "/v1/admin/api-keys", json={"name": "x"}, headers={"X-Admin-Token": "nope"}
        )
        r2 = await c.post("/v1/admin/api-keys", json={"name": "x"})
    assert r.status_code == 401 and r2.status_code == 401


async def test_unknown_route_uses_error_format(client: httpx.AsyncClient) -> None:
    r = await client.get("/v1/nope")
    assert r.status_code == 404 and r.json()["error"]["code"] == "not_found"


class _RedisDown:
    async def take_token(self, *_: Any, **__: Any) -> tuple[bool, int]:
        from redis.exceptions import ConnectionError as RedisConnectionError

        raise RedisConnectionError("connection refused")


async def test_redis_down_is_503_not_500_and_never_fails_open() -> None:
    app = _app()
    app.dependency_overrides[require_api_key] = lambda: KEY
    app.state.saferun.scripts = cast(Any, _RedisDown())
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
        r = await c.post("/v1/runs", json={"code": "print(1)"})
    assert r.status_code == 503
    assert r.json()["error"]["code"] == "unavailable"
    assert r.headers["retry-after"] == "5"
