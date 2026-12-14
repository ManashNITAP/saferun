"""A small job queue on Redis Streams with a consumer group (SPEC 8.5, ADR 0006).

How it works, in plain words:

* A **stream** is an append-only log. ``XADD`` appends a message (here just
  ``kind`` + ``run_id``) and Redis gives it an id like ``1702546000000-0``.
* A **consumer group** lets several workers share one stream: each message is
  delivered to exactly one consumer of the group (``XREADGROUP ... >``).
* A delivered message sits in the group's **Pending Entries List (PEL)** until the
  consumer acknowledges it with ``XACK``. If a worker crashes before acking, the
  message stays pending, so it is never lost.
* ``XAUTOCLAIM`` lets a healthy worker take over messages that have been pending
  for too long (their owner probably died).

That gives **at-least-once** delivery: a message can be delivered twice (worker
crashed after doing the work but before ``XACK``). The executor makes duplicates
harmless with a conditional ``queued -> running`` update (ADR 0009).
"""

from __future__ import annotations

from typing import Any

from redis.asyncio import Redis
from redis.exceptions import ResponseError

from saferun.queue.client import MAX_BLOCK_MS
from saferun.queue.keys import GROUP, RUNS_STREAM

# Approximate cap on the stream length. Acked entries are history; trimming keeps
# memory bounded. It is far above any realistic backlog of *pending* jobs.
STREAM_MAXLEN = 100_000

Message = tuple[str, dict[str, str]]


async def ensure_group(r: Redis, stream: str = RUNS_STREAM, group: str = GROUP) -> None:
    """Create the consumer group (and the stream) if they do not exist yet."""
    try:
        await r.xgroup_create(stream, group, id="0", mkstream=True)
    except ResponseError as exc:
        if "BUSYGROUP" not in str(exc):  # already exists: fine
            raise


async def enqueue(r: Redis, stream: str = RUNS_STREAM, **fields: str) -> str:
    """Append a job. Fields are tiny (``kind``, ``run_id``); data lives in Postgres."""
    payload: dict[Any, Any] = dict(fields)
    msg_id: Any = await r.xadd(stream, payload, maxlen=STREAM_MAXLEN, approximate=True)
    return str(msg_id)


async def read(
    r: Redis,
    consumer: str,
    *,
    block_ms: int = MAX_BLOCK_MS,
    count: int = 1,
    stream: str = RUNS_STREAM,
    group: str = GROUP,
) -> list[Message]:
    """Get new messages for ``consumer`` (blocks up to ``block_ms``)."""
    resp: Any = await r.xreadgroup(group, consumer, {stream: ">"}, count=count, block=block_ms)
    out: list[Message] = []
    for _stream, entries in resp or []:
        for msg_id, fields in entries:
            out.append((str(msg_id), dict(fields)))
    return out


async def ack(r: Redis, msg_id: str, stream: str = RUNS_STREAM, group: str = GROUP) -> None:
    """Acknowledge: remove the message from the pending list."""
    await r.xack(stream, group, msg_id)


async def autoclaim(
    r: Redis,
    consumer: str,
    min_idle_ms: int,
    *,
    count: int = 20,
    stream: str = RUNS_STREAM,
    group: str = GROUP,
) -> list[Message]:
    """Take over messages pending longer than ``min_idle_ms`` (one full scan)."""
    claimed: list[Message] = []
    start = "0-0"
    while True:
        resp: Any = await r.xautoclaim(stream, group, consumer, min_idle_ms, start, count=count)
        next_start, entries = resp[0], resp[1]
        for msg_id, fields in entries:
            if fields is None:  # entry was trimmed from the stream meanwhile
                await ack(r, str(msg_id), stream, group)
                continue
            claimed.append((str(msg_id), dict(fields)))
        if str(next_start) == "0-0":
            return claimed
        start = str(next_start)


async def pending_count(r: Redis, stream: str = RUNS_STREAM, group: str = GROUP) -> int:
    """Number of delivered-but-unacked messages (useful in tests and metrics)."""
    info: Any = await r.xpending(stream, group)
    return int(info["pending"]) if info else 0
