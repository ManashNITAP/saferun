"""The worker's background teardown queue (ADR 0036)."""

from __future__ import annotations

import asyncio

from saferun.worker.executor import Cleanup


async def test_runs_everything_with_bounded_concurrency() -> None:
    c = Cleanup(limit=2)
    running = 0
    peak = 0
    done: list[int] = []

    async def teardown(i: int) -> None:
        nonlocal running, peak
        running += 1
        peak = max(peak, running)
        await asyncio.sleep(0.01)
        running -= 1
        done.append(i)

    for i in range(6):
        c.submit(lambda i=i: teardown(i), f"t{i}")
    assert c.pending == 6
    await c.drain(timeout_s=5)
    assert sorted(done) == list(range(6)) and peak == 2 and c.pending == 0


async def test_a_failing_teardown_does_not_stop_the_others() -> None:
    c = Cleanup(limit=1)
    done: list[str] = []

    async def boom() -> None:
        raise RuntimeError("docker said no")

    async def ok() -> None:
        done.append("ok")

    c.submit(boom, "boom")
    c.submit(ok, "ok")
    await c.drain(timeout_s=5)
    assert done == ["ok"] and c.pending == 0


async def test_drain_is_bounded() -> None:
    c = Cleanup()
    release = asyncio.Event()
    c.submit(release.wait, "stuck")
    await c.drain(timeout_s=0.05)  # returns although the task is still waiting
    assert c.pending == 1
    release.set()
    await c.drain(timeout_s=5)
    assert c.pending == 0


async def test_work_starts_only_when_submitted_task_runs() -> None:
    """submit() takes a factory, so nothing is created (or leaked) before it runs."""
    c = Cleanup()
    calls: list[str] = []

    async def teardown() -> None:
        calls.append("ran")

    c.submit(teardown, "x")
    assert calls == []
    await c.drain(timeout_s=5)
    assert calls == ["ran"]
