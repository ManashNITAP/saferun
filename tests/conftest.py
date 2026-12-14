"""Shared fixtures for tests that talk to a running SafeRun API.

Point them at a stack with ``SAFERUN_TEST_API_URL`` (the ``tests`` compose service
sets ``http://api:8000``; on the host the default is ``http://127.0.0.1:8000``).
The admin token comes from ``SAFERUN_ADMIN_TOKEN`` / ``.env``.
"""

from __future__ import annotations

import base64
import os
import time
import uuid
from collections.abc import Iterator
from typing import Any

import httpx
import pytest

from saferun.config import Settings

API_URL = os.environ.get("SAFERUN_TEST_API_URL", "http://127.0.0.1:8000")
TERMINAL = {"succeeded", "failed", "timed_out", "killed", "error", "cancelled"}


def b64(data: bytes) -> str:
    return base64.b64encode(data).decode()


class SafeRunClient:
    """Tiny synchronous client used by integration and attack tests."""

    def __init__(self, key: str, key_id: str) -> None:
        self.key = key
        self.key_id = key_id
        self.http = httpx.Client(
            base_url=API_URL, headers={"Authorization": f"Bearer {key}"}, timeout=120
        )

    def post_run(
        self, code: str, *, headers: dict[str, str] | None = None, **body: Any
    ) -> httpx.Response:
        return self.http.post("/v1/runs", json={"code": code, **body}, headers=headers)

    def run(
        self, code: str, *, files: dict[str, bytes] | None = None, **body: Any
    ) -> dict[str, Any]:
        """Submit with wait=true and, if needed, poll until the run is finished."""
        payload: dict[str, Any] = {"wait": True, **body}
        if files:
            payload["files"] = [{"path": p, "content_b64": b64(c)} for p, c in files.items()]
        r = self.post_run(code, **payload)
        assert r.status_code in (200, 202), r.text
        data = r.json()
        return data if data["status"] in TERMINAL else self.wait(data["run_id"])

    def wait(self, run_id: str, timeout: float = 120) -> dict[str, Any]:
        deadline = time.monotonic() + timeout
        while True:
            data: dict[str, Any] = self.http.get(f"/v1/runs/{run_id}").json()
            if data["status"] in TERMINAL or time.monotonic() > deadline:
                return data
            time.sleep(0.2)

    def close(self) -> None:
        self.http.close()


def admin_token() -> str:
    return os.environ.get("SAFERUN_ADMIN_TOKEN") or Settings().admin_token


def create_key(name: str, **limits: Any) -> SafeRunClient:
    r = httpx.post(
        f"{API_URL}/v1/admin/api-keys",
        json={"name": name, **limits},
        headers={"X-Admin-Token": admin_token()},
        timeout=30,
    )
    assert r.status_code == 201, f"cannot create API key ({r.status_code}): {r.text}"
    data = r.json()
    return SafeRunClient(data["key"], data["id"])


def revoke_key(key_id: str) -> httpx.Response:
    return httpx.post(
        f"{API_URL}/v1/admin/api-keys/{key_id}/revoke",
        headers={"X-Admin-Token": admin_token()},
        timeout=30,
    )


@pytest.fixture(scope="session")
def api_up() -> None:
    try:
        r = httpx.get(f"{API_URL}/readyz", timeout=10)
    except httpx.HTTPError as exc:
        pytest.fail(f"SafeRun API not reachable at {API_URL}: {exc}")
    assert r.status_code == 200, r.text


@pytest.fixture(scope="session")
def api(api_up: None) -> Iterator[SafeRunClient]:
    """A client with generous limits so tests are not rate limited by accident."""
    c = create_key(f"tests-{uuid.uuid4().hex[:6]}", rate_per_minute=10_000, max_concurrent=50)
    yield c
    c.close()


@pytest.fixture(scope="session")
def other_api(api_up: None) -> Iterator[SafeRunClient]:
    """A second tenant, for cross-tenant isolation checks."""
    c = create_key(f"tests-other-{uuid.uuid4().hex[:6]}", rate_per_minute=10_000, max_concurrent=50)
    yield c
    c.close()


def sandbox_containers(client: Any, **labels: str) -> list[dict[str, Any]]:
    """SafeRun containers (``saferun=1`` plus ``saferun.<k>=<v>`` labels) as raw dicts.

    One API call. ``client.containers.list()`` instead inspects each container in
    turn, which fails with 404 when one is removed in between (races with the
    pool and the reaper).
    """
    filters = ["saferun=1", *[f"saferun.{k}={v}" for k, v in labels.items()]]
    found: list[dict[str, Any]] = client.api.containers(all=True, filters={"label": filters})
    return found


def assert_no_leaked_sandboxes(client: Any, timeout: float = 30) -> None:
    """SPEC 9.5: after a suite, only pool or session sandboxes, and no run networks,
    may exist.

    One-shot run sandboxes are destroyed right after their result is recorded (so
    give in-flight cleanup ``timeout`` seconds). ``client`` is a docker client.
    """
    allowed = {"pool", "session"}
    deadline = time.monotonic() + timeout
    while True:
        leaked = [
            c
            for c in sandbox_containers(client)
            if (c.get("Labels") or {}).get("saferun.kind") not in allowed
            and (c.get("Labels") or {}).get("saferun.kind") != "test"  # driver tests' own
        ]
        if not leaked or time.monotonic() > deadline:
            break
        time.sleep(1)
    assert not leaked, [(c["Id"][:12], (c.get("Labels") or {}).get("saferun.kind")) for c in leaked]
    # Allowlist runs create a private network each; it must go with the run.
    while True:
        nets = [n["Name"] for n in client.api.networks() if n["Name"].startswith("saferun-run-")]
        if not nets or time.monotonic() > deadline:
            break
        time.sleep(1)
    assert not nets, f"leaked run networks: {nets}"
