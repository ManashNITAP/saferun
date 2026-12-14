"""Phase 3 acceptance: queue + workers + live streaming + rate limits.

Runs against the compose stack (2 worker replicas). Uses the Docker socket only
to *inspect* the stack (which containers mount the socket, which sandboxes exist)
and, in the chaos test, to kill a worker.
"""

from __future__ import annotations

import json
import os
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from typing import Any

import docker
import pytest
import redis
from websockets.exceptions import ConnectionClosed
from websockets.sync.client import ClientConnection, connect

from saferun.queue import keys
from tests.conftest import API_URL, TERMINAL, SafeRunClient, b64, create_key, sandbox_containers

pytestmark = pytest.mark.integration

WS_URL = API_URL.replace("http://", "ws://").replace("https://", "wss://")
SOCKET = "/var/run/docker.sock"
PROJECT = os.environ.get("COMPOSE_PROJECT_NAME", "saferun")


def _redis() -> redis.Redis:
    url = os.environ.get("SAFERUN_REDIS_URL", "redis://127.0.0.1:56379/0")
    return redis.Redis.from_url(url, decode_responses=True)


def _service_containers(client: docker.DockerClient, service: str) -> list[Any]:
    return client.containers.list(
        filters={
            "label": [
                f"com.docker.compose.project={PROJECT}",
                f"com.docker.compose.service={service}",
            ]
        }
    )


def _mounts_socket(container: Any) -> bool:
    return any(m.get("Destination") == SOCKET for m in container.attrs.get("Mounts", []))


def _wait_status(
    api: SafeRunClient, run_id: str, wanted: set[str], timeout: float
) -> dict[str, Any]:
    deadline = time.monotonic() + timeout
    while True:
        run: dict[str, Any] = api.http.get(f"/v1/runs/{run_id}").json()
        if run["status"] in wanted or time.monotonic() > deadline:
            return run
        time.sleep(0.2)


# --------------------------------------------------------- least privilege
def test_only_workers_mount_the_docker_socket(docker_client: docker.DockerClient) -> None:
    apis = _service_containers(docker_client, "api")
    workers = _service_containers(docker_client, "worker")
    assert apis, "api container not found"
    assert len(workers) == 2, "expected 2 worker replicas"
    assert not any(_mounts_socket(c) for c in apis), "the API must not have Docker access"
    assert all(_mounts_socket(c) for c in workers)
    for c in apis + workers:
        assert c.attrs["Config"]["User"] not in ("", "0", "root"), f"{c.name} runs as root"


# ------------------------------------------------------- 50 concurrent runs
def test_50_concurrent_runs_complete_correctly(api_up: None) -> None:
    client = create_key(
        f"tests-burst-{uuid.uuid4().hex[:6]}", rate_per_minute=1000, max_concurrent=50
    )
    try:
        code = "import os\nn = int(open('n.txt').read())\nprint(n * n)\n"

        def submit(n: int) -> str:
            r = client.post_run(
                code, files=[{"path": "n.txt", "content_b64": b64(str(n).encode())}]
            )
            assert r.status_code == 202, r.text
            return str(r.json()["run_id"])

        with ThreadPoolExecutor(max_workers=50) as pool:
            run_ids = list(pool.map(submit, range(50)))

        results = [client.wait(rid, timeout=400) for rid in run_ids]
        bad = [
            (r["run_id"], r["status"], r["stderr"][-300:])
            for r in results
            if r["status"] != "succeeded"
        ]
        assert not bad, f"{len(bad)} runs did not succeed: {bad[:3]}"
        for n, r in enumerate(results):
            assert r["stdout"] == f"{n * n}\n"
            assert r["attempt"] == 1
        # Every finished run gave its concurrency slot back.
        assert _redis().scard(keys.active_runs(client.key_id)) == 0
    finally:
        client.close()


# ------------------------------------------------------------ WebSocket
TICKS = "import time\nfor i in range(6):\n    print(f'tick {i}')\n    time.sleep(0.5)\n"


def _collect(ws: ClientConnection, timeout: float = 90) -> list[tuple[float, dict[str, Any]]]:
    """Read messages until ``end``; each with its arrival time."""
    out: list[tuple[float, dict[str, Any]]] = []
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        msg = json.loads(ws.recv(timeout=deadline - time.monotonic()))
        out.append((time.monotonic(), msg))
        if msg["type"] == "end":
            return out
    raise AssertionError("no end event")


def _stdout(messages: list[tuple[float, dict[str, Any]]]) -> str:
    return "".join(m["data"] for _, m in messages if m["type"] == "stdout")


def test_websocket_live_output_then_late_replay(api: SafeRunClient) -> None:
    run_id = api.post_run(TICKS, timeout_s=30).json()["run_id"]
    expected = "".join(f"tick {i}\n" for i in range(6))

    # Connected before the run starts: output arrives while the run is going.
    with connect(
        f"{WS_URL}/v1/runs/{run_id}/stream",
        additional_headers={"Authorization": f"Bearer {api.key}"},
    ) as ws:
        live = _collect(ws)
    assert _stdout(live) == expected
    first_tick = next(t for t, m in live if m["type"] == "stdout")
    end_t, end = live[-1]
    assert end == {"type": "end", "status": "succeeded", "exit_code": 0}
    assert end_t - first_tick > 1.5, "output was not streamed live (arrived all at once)"

    # Connected after the run finished: full replay from the start of the log,
    # this time authenticating with a first message (the browser way).
    with connect(f"{WS_URL}/v1/runs/{run_id}/stream") as ws:
        ws.send(json.dumps({"type": "auth", "token": api.key}))
        late = _collect(ws)
    assert _stdout(late) == expected
    assert late[-1][1]["status"] == "succeeded"


def test_websocket_rejects_bad_auth_and_other_tenants(
    api: SafeRunClient, other_api: SafeRunClient
) -> None:
    run_id = api.run("print('mine')")["run_id"]
    url = f"{WS_URL}/v1/runs/{run_id}/stream"

    with connect(url, additional_headers={"Authorization": "Bearer sr_wrong"}) as ws:
        with pytest.raises(ConnectionClosed) as e:
            ws.recv(timeout=10)
        assert e.value.rcvd is not None and e.value.rcvd.code == 4401

    # A key in the URL is ignored (URLs end up in logs): no auth -> 4401 after 5 s.
    with connect(f"{url}?token={api.key}") as ws:
        with pytest.raises(ConnectionClosed) as e:
            ws.recv(timeout=15)
        assert e.value.rcvd is not None and e.value.rcvd.code == 4401

    # Another tenant's key: the run "does not exist" for them.
    with connect(url, additional_headers={"Authorization": f"Bearer {other_api.key}"}) as ws:
        with pytest.raises(ConnectionClosed) as e:
            ws.recv(timeout=10)
        assert e.value.rcvd is not None and e.value.rcvd.code == 4404


# --------------------------------------------------------- rate limits
def test_rate_limit_returns_429_with_retry_after(api_up: None) -> None:
    client = create_key(f"tests-rate-{uuid.uuid4().hex[:6]}", rate_per_minute=3, max_concurrent=10)
    try:
        run_ids = []
        for _ in range(3):  # bucket capacity = rate_per_minute
            r = client.post_run("print(1)")
            assert r.status_code == 202, r.text
            run_ids.append(r.json()["run_id"])
        r = client.post_run("print(1)")
        assert r.status_code == 429
        assert r.json()["error"]["code"] == "rate_limited"
        retry_after = int(r.headers["Retry-After"])
        assert 1 <= retry_after <= 20  # 3/min = one token every 20 s
        for rid in run_ids:
            assert client.wait(rid)["status"] == "succeeded"
    finally:
        client.close()


def test_concurrency_limit_returns_429_then_frees_slot(api_up: None) -> None:
    client = create_key(f"tests-conc-{uuid.uuid4().hex[:6]}", rate_per_minute=100, max_concurrent=1)
    try:
        first = client.post_run("import time\ntime.sleep(2)\nprint('a')")
        assert first.status_code == 202
        r = client.post_run("print('b')")
        assert r.status_code == 429
        assert r.json()["error"]["code"] == "concurrency_limited"
        assert r.headers["Retry-After"] == "1"
        assert client.wait(first.json()["run_id"])["status"] == "succeeded"
        assert client.run("print('c')")["stdout"] == "c\n"  # slot was released
    finally:
        client.close()


# --------------------------------------------------------------- cancel
def test_cancel_running_run_stops_it_and_removes_sandbox(
    api: SafeRunClient, docker_client: docker.DockerClient
) -> None:
    # memory_mb=512: not the pool's profile, so a cold sandbox labelled with the run id
    resp = api.post_run(
        "print('started', flush=True)\nimport time\ntime.sleep(50)", timeout_s=60, memory_mb=512
    )
    run_id = resp.json()["run_id"]
    # "running" means claimed; the sandbox may still be starting. Cancel only once
    # the code has printed its first line (seen in the run's live log).
    log_key = keys.run_log(run_id)
    deadline = time.monotonic() + 90
    while not any(f.get("data") == "started\n" for _, f in _redis().xrange(log_key)):
        assert time.monotonic() < deadline, "the run never started"
        time.sleep(0.2)

    t0 = time.monotonic()
    r = api.http.post(f"/v1/runs/{run_id}/cancel")
    assert r.status_code == 202, r.text
    final = _wait_status(api, run_id, TERMINAL, timeout=30)
    assert final["status"] == "cancelled"
    assert time.monotonic() - t0 < 15, "cancel took too long"
    # The result is recorded first; the (already killed) sandbox is removed right after.
    deadline = time.monotonic() + 30
    while sandbox_containers(docker_client, run_id=run_id) and time.monotonic() < deadline:
        time.sleep(0.5)
    assert sandbox_containers(docker_client, run_id=run_id) == []

    # Cancelling a finished run is a no-op that reports the final status.
    again = api.http.post(f"/v1/runs/{run_id}/cancel")
    assert again.status_code == 200 and again.json()["status"] == "cancelled"


def test_cancel_queued_run(api_up: None) -> None:
    client = create_key(f"tests-cq-{uuid.uuid4().hex[:6]}", rate_per_minute=100, max_concurrent=2)
    try:
        # Cancel right after submit: usually the run is still queued (cancelled at
        # once); if a worker already took it, the worker stops it. Either way the
        # result must be "cancelled" and the slot must be free again.
        run_id = client.post_run("import time\ntime.sleep(30)", timeout_s=60).json()["run_id"]
        r = client.http.post(f"/v1/runs/{run_id}/cancel")
        assert r.status_code == 202
        assert r.json()["status"] in ("cancelled", "running")
        final = _wait_status(client, run_id, TERMINAL, timeout=30)
        assert final["status"] == "cancelled"
        assert _redis().scard(keys.active_runs(client.key_id)) == 0
    finally:
        client.close()


# ------------------------------------------------------------ chaos
@pytest.mark.chaos
def test_killing_a_worker_mid_run_triggers_recovery(
    api: SafeRunClient, docker_client: docker.DockerClient
) -> None:
    """SPEC 8.5 recovery: the run's worker dies -> after min_idle (120 s) another
    worker reclaims the message; a one-shot run with attempt < 2 is run again."""
    # memory_mb=512: not the pool's profile, so a cold sandbox labelled with the run id
    run_id = api.post_run(
        "print('attempt starting', flush=True)\nimport time\ntime.sleep(8)\nprint('done')",
        timeout_s=30,
        memory_mb=512,
    ).json()["run_id"]
    assert _wait_status(api, run_id, {"running", *TERMINAL}, timeout=60)["status"] == "running"

    # "running" is set when a worker claims the run, before its sandbox exists.
    deadline = time.monotonic() + 30
    sandboxes: list[dict[str, Any]] = []
    while not sandboxes and time.monotonic() < deadline:
        sandboxes = sandbox_containers(docker_client, run_id=run_id)
        time.sleep(0.2)
    assert len(sandboxes) == 1
    time.sleep(1.0)  # let the code start executing
    owner = sandboxes[0]["Labels"]["saferun.worker"]
    worker = docker_client.containers.get(owner.split("-")[0])  # hostname = container id
    assert worker.labels["com.docker.compose.service"] == "worker"
    worker.kill()  # SIGKILL: no graceful shutdown, no ack, no final status
    try:
        final = _wait_status(api, run_id, TERMINAL, timeout=240)
        assert final["status"] == "succeeded", final
        assert final["attempt"] == 2  # recovered and executed again
        assert final["stdout"] == "attempt starting\ndone\n"

        # The dead worker's sandbox is an orphan: the reaper on the surviving worker
        # must remove it (owner without heartbeat), together with its pool.
        def orphans() -> list[dict[str, Any]]:
            return sandbox_containers(docker_client, worker=owner)

        deadline = time.monotonic() + 120
        while orphans() and time.monotonic() < deadline:
            time.sleep(2)
        assert not orphans(), "the reaper did not remove the dead worker's sandboxes"
    finally:
        worker.reload()
        if worker.status != "running":
            worker.start()
