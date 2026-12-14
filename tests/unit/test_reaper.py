"""Reaper rules that need no Docker: the teardown grace and the lock renewal.

Uses a real Redis for the lock (same database rules as test_queue_redis.py), fake
containers and a fake run table.
"""

from __future__ import annotations

import contextlib
import time
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest
from redis.asyncio import Redis

from saferun.db import repo
from saferun.queue import keys
from saferun.queue.client import make_redis
from saferun.queue.lua import Scripts
from saferun.worker import reaper as reaper_mod
from saferun.worker.reaper import TEARDOWN_GRACE_S, Reaper
from tests.unit.test_queue_redis import REDIS_URL

WORKER = "worker-self"


@pytest.fixture
async def r() -> AsyncIterator[Redis]:
    client = make_redis(REDIS_URL)
    if int(client.connection_pool.connection_kwargs.get("db", 0)) == 0:
        await client.aclose()
        pytest.fail("SAFERUN_TEST_REDIS_URL must name a database other than 0 (tests FLUSHDB)")
    try:
        await client.ping()
    except Exception:
        await client.aclose()
        pytest.skip(f"Redis not reachable at {REDIS_URL}")
    await client.flushdb()
    yield client
    await client.flushdb()
    await client.aclose()


class FakeRuntime:
    def __init__(self, containers: list[dict[str, Any]]) -> None:
        self.containers = containers
        self.destroyed: list[str] = []
        self.on_destroy: Any = None

    async def list_sandboxes(self) -> list[dict[str, Any]]:
        return self.containers

    async def destroy_id(self, container_id: str) -> None:
        self.destroyed.append(container_id)
        if self.on_destroy is not None:
            await self.on_destroy()


def run_container(cid: str, run_id: uuid.UUID, age_s: float = 60) -> dict[str, Any]:
    return {
        "Id": cid,
        "Created": time.time() - age_s,
        "Labels": {
            "saferun": "1",
            "saferun.kind": "run",
            "saferun.worker": WORKER,
            "saferun.run_id": str(run_id),
        },
    }


@pytest.fixture
def runs(monkeypatch: pytest.MonkeyPatch) -> dict[uuid.UUID, Any]:
    """A fake run table behind repo.get_run; sessions never expire here."""
    table: dict[uuid.UUID, Any] = {}

    async def get_run(_db: Any, run_id: uuid.UUID) -> Any:
        return table.get(run_id)

    async def nothing(*_a: Any, **_k: Any) -> list[Any]:
        return []

    monkeypatch.setattr(repo, "get_run", get_run)
    monkeypatch.setattr(repo, "expire_due_sessions", nothing)
    monkeypatch.setattr(repo, "fail_stuck_starting_sessions", nothing)
    return table


def make_reaper(r: Redis, runtime: FakeRuntime) -> Reaper:
    @contextlib.asynccontextmanager
    async def db() -> AsyncIterator[Any]:
        yield SimpleNamespace(commit=_noop)

    svc = SimpleNamespace(
        redis=r,
        scripts=Scripts(r),
        worker_id=WORKER,
        db=db,
        settings=SimpleNamespace(pool_max_idle_seconds=600, proxy_container="proxy"),
        networks=None,
    )
    return Reaper(svc, runtime)  # type: ignore[arg-type]


async def _noop() -> None:
    return None


def finished(seconds_ago: float) -> Any:
    return SimpleNamespace(
        status="succeeded", finished_at=datetime.now(UTC) - timedelta(seconds=seconds_ago)
    )


async def test_just_finished_run_is_left_to_its_worker(
    r: Redis, runs: dict[uuid.UUID, Any]
) -> None:
    recent, old, running, missing = (uuid.uuid4() for _ in range(4))
    runs[recent] = finished(10)
    runs[old] = finished(TEARDOWN_GRACE_S + 60)
    runs[running] = SimpleNamespace(status="running", finished_at=None)
    runtime = FakeRuntime(
        [
            run_container("recent", recent),
            run_container("old", old),
            run_container("running", running),
            run_container("missing", missing),
        ]
    )
    counts = await make_reaper(r, runtime).run_once()
    assert sorted(runtime.destroyed) == ["missing", "old"]
    assert counts is not None and counts["container"] == 2


async def test_finished_run_without_finished_at_counts_as_old(
    r: Redis, runs: dict[uuid.UUID, Any]
) -> None:
    rid = uuid.uuid4()
    runs[rid] = SimpleNamespace(status="error", finished_at=None)
    runtime = FakeRuntime([run_container("c", rid)])
    await make_reaper(r, runtime).run_once()
    assert runtime.destroyed == ["c"]


async def test_pass_stops_when_another_worker_holds_the_lock(
    r: Redis, runs: dict[uuid.UUID, Any]
) -> None:
    # Three orphans. While the first removal is slow, our lock expires and another
    # worker takes it: this pass must stop instead of racing that worker's pass,
    # and must not release the other worker's lock.
    runtime = FakeRuntime([run_container(f"c{i}", uuid.uuid4()) for i in range(3)])

    async def lock_taken_over() -> None:
        await r.set(keys.REAPER_LOCK, "other-worker:1234", px=25_000)

    runtime.on_destroy = lock_taken_over
    counts = await make_reaper(r, runtime).run_once()
    assert runtime.destroyed == ["c0"]
    assert counts is not None and counts["container"] == 1
    assert await r.get(keys.REAPER_LOCK) == "other-worker:1234"


async def test_lock_is_renewed_during_a_long_pass(r: Redis, runs: dict[uuid.UUID, Any]) -> None:
    runtime = FakeRuntime([run_container(f"c{i}", uuid.uuid4()) for i in range(2)])
    ttls: list[int] = []

    async def shorten_then_observe() -> None:
        # Pretend most of the TTL is used up; the next removal must extend it.
        ttls.append(int(await r.pttl(keys.REAPER_LOCK)))
        await r.pexpire(keys.REAPER_LOCK, 1_000)

    runtime.on_destroy = shorten_then_observe
    await make_reaper(r, runtime).run_once()
    assert runtime.destroyed == ["c0", "c1"]
    # Renewed to LOCK_TTL_S before the second removal (it had been cut to 1 s).
    assert 20_000 < ttls[1] <= reaper_mod.LOCK_TTL_S * 1000, ttls
    assert await r.get(keys.REAPER_LOCK) is None  # released at the end
