"""Warm pool logic with an in-memory fake runtime (no Docker).

The real-Docker behaviour (warm start time, no data shared between runs) is in
tests/integration/test_pool_sessions.py.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import AsyncIterator, Callable

import pytest

from saferun.metrics import POOL_HITS, POOL_MISSES
from saferun.sandbox.pool import WarmPool
from saferun.sandbox.runtime import SandboxError, SandboxHandle, SandboxSpec


class FakeRuntime:
    name = "runc"

    def __init__(self) -> None:
        self.created: list[SandboxHandle] = []
        self.destroyed: list[str] = []
        self.dead: set[str] = set()
        self.fail = False

    async def create(self, spec: SandboxSpec) -> SandboxHandle:
        await asyncio.sleep(0.01)
        if self.fail:
            raise SandboxError("sandbox_create_failed", "docker is down")
        h = SandboxHandle(id=f"c{len(self.created)}", spec=spec, created_at=time.time())
        self.created.append(h)
        return h

    async def destroy(self, h: SandboxHandle) -> None:
        self.destroyed.append(h.id)

    async def is_running(self, h: SandboxHandle) -> bool:
        return h.id not in self.dead


async def until(cond: Callable[[], bool], timeout: float = 5.0) -> None:
    deadline = time.monotonic() + timeout
    while not cond():
        assert time.monotonic() < deadline, "condition not reached"
        await asyncio.sleep(0.01)


@pytest.fixture
async def rt() -> FakeRuntime:
    return FakeRuntime()


@pytest.fixture
async def pool(rt: FakeRuntime) -> AsyncIterator[WarmPool]:
    p = WarmPool(rt, "img", "w1", target=3, max_idle_s=600)  # type: ignore[arg-type]
    task = asyncio.create_task(p.run())
    yield p
    await p.close()
    await task


async def test_fills_to_target_with_labelled_default_sandboxes(
    pool: WarmPool, rt: FakeRuntime
) -> None:
    await until(lambda: pool.size() == 3)
    await asyncio.sleep(0.1)
    assert len(rt.created) == 3  # does not overshoot
    spec = rt.created[0].spec
    assert spec.labels["saferun.kind"] == "pool" and spec.labels["saferun.worker"] == "w1"
    assert spec.network == "none" and spec.memory_mb == 256 and spec.cpus == 0.5


async def test_acquire_is_single_use_and_refills(pool: WarmPool, rt: FakeRuntime) -> None:
    await until(lambda: pool.size() == 3)
    hits = POOL_HITS._value.get()
    got = [await pool.acquire() for _ in range(3)]
    assert [h.id for h in got if h] == ["c0", "c1", "c2"]  # oldest first, never repeated
    assert POOL_HITS._value.get() == hits + 3
    await until(lambda: pool.size() == 3)
    nxt = await pool.acquire()
    assert nxt is not None and nxt.id not in {"c0", "c1", "c2"}


async def test_dead_sandbox_is_skipped_and_destroyed(pool: WarmPool, rt: FakeRuntime) -> None:
    await until(lambda: pool.size() == 3)
    rt.dead.add("c0")
    h = await pool.acquire()
    assert h is not None and h.id == "c1"
    assert "c0" in rt.destroyed


async def test_empty_pool_is_a_miss(rt: FakeRuntime) -> None:
    p = WarmPool(rt, "img", "w1", target=0, max_idle_s=600)  # type: ignore[arg-type]
    misses = POOL_MISSES._value.get()
    assert await p.acquire() is None
    assert POOL_MISSES._value.get() == misses + 1


async def test_old_sandboxes_are_recycled(rt: FakeRuntime) -> None:
    p = WarmPool(rt, "img", "w1", target=2, max_idle_s=600)  # type: ignore[arg-type]
    task = asyncio.create_task(p.run())
    await until(lambda: p.size() == 2)
    p.max_idle_s = -1  # everything is now too old (age 0 is possible: coarse clocks)
    p._wake.set()
    await until(lambda: {"c0", "c1"} <= set(rt.destroyed))
    await until(lambda: p.size() == 2)  # replaced by fresh ones
    await p.close()
    await task


async def test_close_destroys_idle_and_stops_refilling(rt: FakeRuntime) -> None:
    p = WarmPool(rt, "img", "w1", target=3, max_idle_s=600)  # type: ignore[arg-type]
    task = asyncio.create_task(p.run())
    await until(lambda: p.size() == 3)
    await p.close()
    await task
    assert p.size() == 0
    assert sorted(rt.destroyed) == sorted(h.id for h in rt.created)
    await asyncio.sleep(0.1)
    assert len(rt.created) == 3


async def test_create_failures_back_off_instead_of_spinning(rt: FakeRuntime) -> None:
    rt.fail = True
    p = WarmPool(rt, "img", "w1", target=2, max_idle_s=600)  # type: ignore[arg-type]
    task = asyncio.create_task(p.run())
    await asyncio.sleep(0.5)
    assert p.size() == 0
    rt.fail = False
    p._wake.set()
    await until(lambda: p.size() == 2, timeout=10)
    await p.close()
    await task
