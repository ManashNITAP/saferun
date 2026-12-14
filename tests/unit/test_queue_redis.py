"""Queue, rate-limit and lock primitives against a real Redis (no Docker needed).

These need a Redis server. They use their own database number and refuse to run
on database 0 (the one the dev stack uses), because each test starts with FLUSHDB.

    local (dev stack up):  redis://127.0.0.1:56379/15   (the default)
    CI:                    SAFERUN_TEST_REDIS_URL=redis://127.0.0.1:6379/15
"""

from __future__ import annotations

import asyncio
import os
import uuid
from collections.abc import AsyncIterator

import pytest
from redis.asyncio import Redis

from saferun.queue import keys, streams
from saferun.queue.client import make_redis
from saferun.queue.lua import Scripts
from saferun.worker.livelog import LiveLog

REDIS_URL = os.environ.get("SAFERUN_TEST_REDIS_URL", "redis://127.0.0.1:56379/15")
STREAM = "test:runs"
GROUP = "test-workers"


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


@pytest.fixture
def scripts(r: Redis) -> Scripts:
    return Scripts(r)


# --------------------------------------------------------------- token bucket
async def test_bucket_allows_burst_up_to_capacity_then_429(scripts: Scripts) -> None:
    key = uuid.uuid4()
    t0 = 1_000_000
    results = [await scripts.take_token(key, 60, now_ms=t0) for _ in range(60)]
    assert all(ok for ok, _ in results)
    ok, retry_ms = await scripts.take_token(key, 60, now_ms=t0)
    assert not ok
    assert retry_ms == 1000  # 60/min = one token per second


async def test_bucket_refills_over_time(scripts: Scripts) -> None:
    key = uuid.uuid4()
    t0 = 1_000_000
    for _ in range(60):
        await scripts.take_token(key, 60, now_ms=t0)
    ok, retry_ms = await scripts.take_token(key, 60, now_ms=t0 + 500)
    assert (ok, retry_ms) == (False, 500)  # half a token so far
    assert (await scripts.take_token(key, 60, now_ms=t0 + 1000))[0]
    assert not (await scripts.take_token(key, 60, now_ms=t0 + 1000))[0]


async def test_bucket_never_exceeds_capacity_after_idle(scripts: Scripts) -> None:
    key = uuid.uuid4()
    t0 = 1_000_000
    await scripts.take_token(key, 10, now_ms=t0)
    later = t0 + 3_600_000  # an hour idle would be 600 tokens without the cap
    allowed = sum([(await scripts.take_token(key, 10, now_ms=later))[0] for _ in range(20)])
    assert allowed == 10


async def test_bucket_is_atomic_under_concurrency(scripts: Scripts) -> None:
    """100 simultaneous requests against a 10-token bucket: exactly 10 pass."""
    key = uuid.uuid4()
    results = await asyncio.gather(*[scripts.take_token(key, 10) for _ in range(100)])
    assert sum(ok for ok, _ in results) == 10


async def test_bucket_keys_are_independent(scripts: Scripts) -> None:
    a, b = uuid.uuid4(), uuid.uuid4()
    for _ in range(5):
        await scripts.take_token(a, 5, now_ms=0)
    assert not (await scripts.take_token(a, 5, now_ms=0))[0]
    assert (await scripts.take_token(b, 5, now_ms=0))[0]


async def test_bucket_key_expires(r: Redis, scripts: Scripts) -> None:
    key = uuid.uuid4()
    await scripts.take_token(key, 60)
    ttl = await r.pttl(keys.rate_bucket(key))
    assert 0 < ttl <= 61_000


# ---------------------------------------------------------- concurrency slots
async def test_slots_limit_and_release(scripts: Scripts) -> None:
    key = uuid.uuid4()
    a, b, c = (uuid.uuid4() for _ in range(3))
    assert await scripts.acquire_slot(key, 2, a)
    assert await scripts.acquire_slot(key, 2, b)
    assert not await scripts.acquire_slot(key, 2, c)
    assert await scripts.acquire_slot(key, 2, a)  # same run again: idempotent
    await scripts.release_slot(key, a)
    assert await scripts.acquire_slot(key, 2, c)


async def test_slots_are_atomic_under_concurrency(r: Redis, scripts: Scripts) -> None:
    key = uuid.uuid4()
    results = await asyncio.gather(*[scripts.acquire_slot(key, 5, uuid.uuid4()) for _ in range(50)])
    assert sum(results) == 5
    assert await r.scard(keys.active_runs(key)) == 5  # type: ignore[misc]


# ------------------------------------------------------------- lock + semaphore
async def test_compare_and_delete_only_releases_own_lock(r: Redis, scripts: Scripts) -> None:
    await r.set("test:lock", "owner-1", ex=30)
    assert not await scripts.release_lock("test:lock", "owner-2")
    assert await r.get("test:lock") == "owner-1"
    assert await scripts.release_lock("test:lock", "owner-1")
    assert await r.get("test:lock") is None


async def test_claim_lock_extends_own_takes_free_refuses_other(r: Redis, scripts: Scripts) -> None:
    assert await scripts.claim_lock("test:slock", "run-1", 60_000)  # free: taken
    await r.pexpire("test:slock", 1000)
    assert await scripts.claim_lock("test:slock", "run-1", 60_000)  # ours: extended
    assert await r.pttl("test:slock") > 50_000
    assert not await scripts.claim_lock("test:slock", "run-2", 60_000)  # someone else's
    assert await r.get("test:slock") == "run-1"


async def test_semaphore_limit_release_and_expiry(scripts: Scripts) -> None:
    sem = "test:sem"
    assert await scripts.semaphore_acquire(sem, 2, "a", 60_000)
    assert await scripts.semaphore_acquire(sem, 2, "b", 200)
    assert not await scripts.semaphore_acquire(sem, 2, "c", 60_000)
    assert await scripts.semaphore_acquire(sem, 2, "a", 60_000)  # renewal by a holder
    await asyncio.sleep(0.3)  # "b" expires: a crashed holder cannot block forever
    assert await scripts.semaphore_acquire(sem, 2, "c", 60_000)
    assert not await scripts.semaphore_acquire(sem, 2, "d", 60_000)
    await scripts.semaphore_release(sem, "a")
    assert await scripts.semaphore_acquire(sem, 2, "d", 60_000)


# ------------------------------------------------------------------ streams
async def test_stream_deliver_ack_and_pending(r: Redis) -> None:
    await streams.ensure_group(r, STREAM, GROUP)
    await streams.ensure_group(r, STREAM, GROUP)  # second call is a no-op
    ids = [await streams.enqueue(r, STREAM, kind="run", run_id=str(i)) for i in range(3)]

    got = await streams.read(r, "c1", block_ms=100, count=10, stream=STREAM, group=GROUP)
    assert [m for m, _ in got] == ids
    assert got[0][1] == {"kind": "run", "run_id": "0"}
    assert await streams.pending_count(r, STREAM, GROUP) == 3

    # Each message goes to one consumer only: c2 sees nothing new.
    assert await streams.read(r, "c2", block_ms=100, stream=STREAM, group=GROUP) == []

    await streams.ack(r, ids[0], STREAM, GROUP)
    assert await streams.pending_count(r, STREAM, GROUP) == 2


async def test_autoclaim_takes_over_unacked_messages(r: Redis) -> None:
    await streams.ensure_group(r, STREAM, GROUP)
    for i in range(25):  # more than one XAUTOCLAIM page (count=20)
        await streams.enqueue(r, STREAM, kind="run", run_id=str(i))
    await streams.read(r, "dead-worker", block_ms=100, count=25, stream=STREAM, group=GROUP)

    # Not idle long enough yet: nothing to claim.
    assert await streams.autoclaim(r, "c2", 60_000, stream=STREAM, group=GROUP) == []

    claimed = await streams.autoclaim(r, "c2", 0, stream=STREAM, group=GROUP)
    assert sorted(int(f["run_id"]) for _, f in claimed) == list(range(25))
    info = await r.xpending_range(STREAM, GROUP, min="-", max="+", count=100)
    assert {p["consumer"] for p in info} == {"c2"}


async def test_read_blocks_without_socket_timeout(r: Redis) -> None:
    """A full-length block must return "nothing", not raise TimeoutError."""
    await streams.ensure_group(r, STREAM, GROUP)
    assert await streams.read(r, "c1", block_ms=5000, stream=STREAM, group=GROUP) == []


# ----------------------------------------------------------------- live log
async def test_livelog_splits_utf8_safely_and_ends(r: Redis) -> None:
    run_id = uuid.uuid4()
    log = LiveLog(r, run_id, ttl_seconds=120)
    snowman = "☃".encode()  # 3 bytes
    await log.chunk("stdout", b"hi " + snowman[:1])
    await log.chunk("stdout", snowman[1:] + b"\n")
    await log.chunk("stderr", b"bad \xff\n")
    await log.end("succeeded", 0)

    entries = await r.xrange(keys.run_log(run_id))
    fields = [f for _, f in entries]
    text = "".join(f["data"] for f in fields if f["type"] == "stdout")
    assert text == "hi ☃\n"
    assert {"type": "stderr", "data": "bad �\n"} in fields
    assert fields[-1] == {"type": "end", "status": "succeeded", "exit_code": "0"}
    assert 0 < await r.ttl(keys.run_log(run_id)) <= 120


async def test_livelog_open_log_has_safety_ttl(r: Redis) -> None:
    run_id = uuid.uuid4()
    log = LiveLog(r, run_id, ttl_seconds=60)
    await log.chunk("stdout", b"x")
    assert await r.ttl(keys.run_log(run_id)) > 60  # never unbounded, even before end
