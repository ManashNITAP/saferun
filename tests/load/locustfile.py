"""Load tests (SPEC 9.4). Run inside the tests container so the API is on the
compose network:

    docker compose --profile test run --rm tests \
      locust -f tests/load/locustfile.py --headless --host http://api:8000 \
      -u 2 -r 1 -t 4m --csv docs/benchmarks/locust-warm WarmSmallRuns

Pick one user class per run (the last argument):

- ``WarmSmallRuns``: small default-profile runs, paced at 0.25 runs/s per user so
  the warm pools (4 per worker) can refill; most runs are warm.
- ``SaturationRuns``: the same runs with no pause between them: the pools drain,
  runs fall back to cold starts, and the throughput ceiling of the host shows.
- ``MixedColdRuns``: half default runs, half with custom memory (never pooled, so
  always a cold container start).
- ``BurstRateLimited``: one key with a low limit (60/min) hit by many users; most
  requests must get 429 with Retry-After, and the API must stay healthy.

Each class creates its own API key through the admin API (SAFERUN_ADMIN_TOKEN).
"""

from __future__ import annotations

import os
import uuid
from typing import Any

import httpx
from locust import HttpUser, between, constant, constant_throughput, events, task
from locust.env import Environment

HELLO = "print('hello')"
# A little real work: ~50 ms of CPU and some output.
SMALL = "s = sum(i * i for i in range(300_000))\nprint(s)"
TERMINAL = {"succeeded", "failed", "timed_out", "killed", "error", "cancelled"}

_keys: dict[str, str] = {}


def _admin_key(host: str, name: str, **limits: Any) -> str:
    token = os.environ.get("SAFERUN_ADMIN_TOKEN", "")
    r = httpx.post(
        f"{host}/v1/admin/api-keys",
        json={"name": f"{name}-{uuid.uuid4().hex[:6]}", **limits},
        headers={"X-Admin-Token": token},
        timeout=30,
    )
    r.raise_for_status()
    key: str = r.json()["key"]
    return key


@events.test_start.add_listener
def create_keys(environment: Environment, **_: Any) -> None:
    host = environment.host or "http://api:8000"
    # Generous limits for the throughput scenarios: we measure the system, not the
    # limiter. The burst scenario gets a deliberately low limit.
    _keys["load"] = _admin_key(host, "load", rate_per_minute=100_000, max_concurrent=200)
    _keys["burst"] = _admin_key(host, "burst", rate_per_minute=60, max_concurrent=5)


class _RunUser(HttpUser):
    abstract = True
    key_name = "load"

    def on_start(self) -> None:
        self.client.headers["Authorization"] = f"Bearer {_keys[self.key_name]}"

    def submit(self, name: str, **body: Any) -> None:
        """POST with wait=true; a run only counts as a success if it succeeded."""
        with self.client.post(
            "/v1/runs", json={"wait": True, "timeout_s": 10, **body}, name=name, catch_response=True
        ) as resp:
            if resp.status_code not in (200, 202):
                resp.failure(f"HTTP {resp.status_code}: {resp.text[:120]}")
                return
            data = resp.json()
            if data["status"] in TERMINAL and data["status"] != "succeeded":
                resp.failure(f"run {data['status']} ({data.get('error_reason')})")
            elif data["status"] not in TERMINAL:
                # Still queued/running after the server-side wait: count it as slow.
                resp.failure(f"not finished within the wait ({data['status']})")
            else:
                resp.success()


class WarmSmallRuns(_RunUser):
    wait_time = constant_throughput(0.25)

    @task(3)
    def hello(self) -> None:
        self.submit("run hello (default profile)", code=HELLO)

    @task(1)
    def small(self) -> None:
        self.submit("run small cpu (default profile)", code=SMALL)


class SaturationRuns(WarmSmallRuns):
    wait_time = constant(0)


class MixedColdRuns(_RunUser):
    wait_time = between(0.5, 1.5)

    @task
    def default_profile(self) -> None:
        self.submit("run hello (default profile)", code=HELLO)

    @task
    def custom_limits(self) -> None:
        # Custom limits never use the pool: always a cold container start.
        self.submit("run hello (memory_mb=512, cold)", code=HELLO, memory_mb=512)


class BurstRateLimited(_RunUser):
    key_name = "burst"
    wait_time = constant(0.05)

    @task
    def burst(self) -> None:
        with self.client.post(
            "/v1/runs", json={"code": HELLO}, name="burst POST /v1/runs", catch_response=True
        ) as resp:
            if resp.status_code == 202:
                resp.success()
            elif resp.status_code == 429 and resp.headers.get("Retry-After"):
                # Expected: the limiter is doing its job. Counted under its own name.
                resp.success()
                self.environment.events.request.fire(
                    request_type="limit",
                    name=f"429 {resp.json()['error']['code']}",
                    response_time=resp.elapsed.total_seconds() * 1000,
                    response_length=0,
                    exception=None,
                    context={},
                )
            else:
                resp.failure(f"HTTP {resp.status_code}: {resp.text[:120]}")
