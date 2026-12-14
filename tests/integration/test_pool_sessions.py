"""Phase 4 acceptance: warm pool, sessions, reaper (SPEC 8.9, 8.10, 8.12)."""

from __future__ import annotations

import os
import statistics
import time
import uuid
from collections.abc import Callable, Iterator
from typing import Any

import docker
import pytest

from tests.conftest import SafeRunClient, create_key, sandbox_containers

pytestmark = pytest.mark.integration

PROJECT = os.environ.get("COMPOSE_PROJECT_NAME", "saferun")
MEMORY_BOMB = "x = []\nwhile True:\n    x.append(bytearray(8 * 1024 * 1024))\n"


def _until(cond: Callable[[], Any], timeout: float, every: float = 0.5) -> Any:
    deadline = time.monotonic() + timeout
    while True:
        value = cond()
        if value or time.monotonic() > deadline:
            return value
        time.sleep(every)


def _containers(client: docker.DockerClient, **labels: str) -> list[dict[str, Any]]:
    return sandbox_containers(client, **labels)


@pytest.fixture
def session_factory(api: SafeRunClient) -> Iterator[Callable[..., dict[str, Any]]]:
    created: list[tuple[SafeRunClient, str]] = []

    def make(client: SafeRunClient | None = None, **body: Any) -> dict[str, Any]:
        c = client or api
        r = c.http.post("/v1/sessions", json=body)
        assert r.status_code == 201, r.text
        data: dict[str, Any] = r.json()
        created.append((c, data["session_id"]))
        return data

    yield make
    for c, sid in created:
        c.http.delete(f"/v1/sessions/{sid}")


# ---------------------------------------------------------------- warm pool
def test_warm_start_is_much_faster_than_cold(
    api: SafeRunClient, docker_client: docker.DockerClient
) -> None:
    # 2 workers x POOL_TARGET_SIZE idle sandboxes; wait until most are ready.
    assert _until(lambda: len(_containers(docker_client, kind="pool")) >= 6, timeout=120)
    warm = [api.run(f"print({i})") for i in range(5)]
    # Any non-default limit means the pool cannot serve the run: always cold.
    cold = [api.run(f"print({i})", memory_mb=512) for i in range(5)]
    for r in warm + cold:
        assert r["status"] == "succeeded", r
    assert all(r["start_kind"] == "cold" for r in cold)
    warm_hits = [r for r in warm if r["start_kind"] == "warm"]
    assert len(warm_hits) >= 4, [r["start_kind"] for r in warm]

    def med(rs: list[dict[str, Any]], key: str) -> float:
        return statistics.median(r["timings_ms"][key] for r in rs)

    w_start, c_start = med(warm_hits, "sandbox_start"), med(cold, "sandbox_start")
    w_total, c_total = med(warm_hits, "total"), med(cold, "total")
    print(
        f"\n[phase4] sandbox_start median: warm {w_start:.0f} ms, cold {c_start:.0f} ms;"
        f" total median: warm {w_total:.0f} ms, cold {c_total:.0f} ms"
    )
    assert w_start * 10 < c_start
    assert w_total < c_total


# ----------------------------------------------------------------- sessions
def test_session_keeps_files_across_three_runs_then_closes(
    api: SafeRunClient,
    docker_client: docker.DockerClient,
    session_factory: Callable[..., dict[str, Any]],
) -> None:
    s = session_factory(memory_mb=512, cpus=1, idle_timeout_s=600)
    sid = s["session_id"]
    assert s["status"] == "active" and s["memory_mb"] == 512 and s["cpus"] == 1.0
    assert len(_containers(docker_client, session_id=sid)) == 1

    r1 = api.run(
        "import os\n"
        "open('notes.txt', 'w').write('one\\n')\n"
        "p = '/sys/fs/cgroup/memory.max'\n"
        "if not os.path.exists(p):  # gVisor shows a cgroup v1 view\n"
        "    p = '/sys/fs/cgroup/memory/memory.limit_in_bytes'\n"
        "print(open(p).read().strip())",
        session_id=sid,
    )
    assert r1["status"] == "succeeded", r1
    assert r1["start_kind"] == "session" and r1["session_id"] == sid
    assert r1["stdout"].strip() == str(512 * 1024 * 1024)  # the session's own limits

    r2 = api.run(
        "open('notes.txt', 'a').write(open('data/in.txt').read())\nprint('ok')",
        session_id=sid,
        files={"data/in.txt": b"two\n"},
    )
    assert r2["status"] == "succeeded", r2
    r3 = api.run("print(open('notes.txt').read(), end='')", session_id=sid)
    assert r3["stdout"] == "one\ntwo\n"

    closed = api.http.delete(f"/v1/sessions/{sid}")
    assert closed.status_code == 200 and closed.json()["status"] == "closed"
    assert _until(lambda: not _containers(docker_client, session_id=sid), timeout=30)
    after = api.post_run("print(1)", session_id=sid)
    assert after.status_code == 409 and after.json()["error"]["code"] == "session_not_active"


def test_session_limits_are_fixed_and_sessions_are_private(
    api: SafeRunClient,
    other_api: SafeRunClient,
    session_factory: Callable[..., dict[str, Any]],
) -> None:
    sid = session_factory()["session_id"]
    r = api.post_run("print(1)", session_id=sid, memory_mb=1024)
    assert r.status_code == 400  # limits come from the session

    assert other_api.http.get(f"/v1/sessions/{sid}").status_code == 404
    assert other_api.http.delete(f"/v1/sessions/{sid}").status_code == 404
    r = other_api.post_run("print(1)", session_id=sid)
    assert r.status_code == 404 and r.json()["error"]["code"] == "session_not_found"
    assert api.http.get(f"/v1/sessions/{uuid.uuid4()}").status_code == 404
    assert api.http.get(f"/v1/sessions/{sid}").json()["status"] == "active"


def test_session_oom_detected_twice_and_session_survives(
    api: SafeRunClient, session_factory: Callable[..., dict[str, Any]]
) -> None:
    """The cgroup OOM counter never resets inside a container, so each run compares
    against the count before it started (the baseline).

    Under gVisor the memory limit covers the sandbox's own kernel, so an OOM ends
    the whole sandbox: the run is still reported as an OOM, and the session is
    closed (a later run gets 409) instead of surviving."""
    sid = session_factory(memory_mb=128)["session_id"]
    for _ in range(2):
        bomb = api.run(MEMORY_BOMB, session_id=sid, timeout_s=20)
        assert (bomb["status"], bomb["error_reason"]) == ("killed", "oom_killed"), bomb
        if bomb["runtime"] == "runsc":
            session = api.http.get(f"/v1/sessions/{sid}").json()
            assert session["status"] == "error", session
            r = api.post_run("print('alive')", session_id=sid)
            assert r.status_code == 409, r.text
            assert r.json()["error"]["code"] == "session_not_active"
            return
        ok = api.run("print('alive')", session_id=sid)
        assert ok["status"] == "succeeded" and ok["stdout"] == "alive\n"


def test_open_sessions_are_limited_per_key(api_up: None) -> None:
    client = create_key(f"tests-sess-{uuid.uuid4().hex[:6]}", rate_per_minute=100, max_concurrent=1)
    try:
        first = client.http.post("/v1/sessions", json={})
        assert first.status_code == 201, first.text
        second = client.http.post("/v1/sessions", json={})
        assert second.status_code == 429 and second.json()["error"]["code"] == "session_limited"
        client.http.delete(f"/v1/sessions/{first.json()['session_id']}")
        third = client.http.post("/v1/sessions", json={})
        assert third.status_code == 201, third.text
        client.http.delete(f"/v1/sessions/{third.json()['session_id']}")
    finally:
        client.close()


def test_idle_session_expires_and_sandbox_is_destroyed(
    api: SafeRunClient,
    docker_client: docker.DockerClient,
    session_factory: Callable[..., dict[str, Any]],
) -> None:
    sid = session_factory(idle_timeout_s=30)["session_id"]
    assert api.run("print('used once')", session_id=sid)["status"] == "succeeded"
    # idle 30 s + reaper interval 30 s (+ margin)
    status = _until(
        lambda: (s := api.http.get(f"/v1/sessions/{sid}").json()["status"]) != "active" and s,
        timeout=150,
        every=2,
    )
    assert status == "expired"
    assert _until(lambda: not _containers(docker_client, session_id=sid), timeout=30)
    r = api.post_run("print(1)", session_id=sid)
    assert r.status_code == 409 and r.json()["error"]["code"] == "session_not_active"


# ------------------------------------------------------------------ reaper
@pytest.mark.chaos
def test_reaper_removes_sandboxes_of_a_killed_worker(docker_client: docker.DockerClient) -> None:
    workers = docker_client.containers.list(
        filters={
            "label": [
                f"com.docker.compose.project={PROJECT}",
                "com.docker.compose.service=worker",
            ]
        }
    )
    assert len(workers) == 2
    victim = workers[0]
    hostname = victim.attrs["Config"]["Hostname"]

    def victim_pool() -> list[dict[str, Any]]:
        return [
            c
            for c in _containers(docker_client, kind="pool")
            if c["Labels"].get("saferun.worker", "").startswith(f"{hostname}-")
        ]

    assert _until(lambda: len(victim_pool()) >= 1, timeout=120)
    orphan_ids = {c["Id"] for c in victim_pool()}
    victim.kill()  # no graceful shutdown: its pool sandboxes are left behind
    try:
        # heartbeat expires within 15 s; the other worker's reaper runs every 30 s
        def all_gone() -> bool:
            live = {c["Id"] for c in _containers(docker_client, kind="pool")}
            return not (orphan_ids & live)

        assert _until(all_gone, timeout=120, every=2), "orphaned pool sandboxes not reaped"
    finally:
        victim.reload()
        if victim.status != "running":
            victim.start()
