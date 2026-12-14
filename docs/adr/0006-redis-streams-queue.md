# ADR 0006: Own small queue on Redis Streams

- Status: accepted (Phase 3) · Spec: D6

## Context
Runs must go from the API to any of N workers, survive a worker crash, and never
be silently lost.

## Options
- Celery / arq / RQ: ready-made, but hide the delivery model (and the spec rules
  them out so the concepts are learned, not imported).
- RabbitMQ / Kafka: an extra service, overkill on one host.
- **Postgres `SELECT ... FOR UPDATE SKIP LOCKED`:** the main serious alternative.
  No extra moving part, and transactional with the run row. Downsides: workers
  must poll (or use LISTEN/NOTIFY), and stuck-job recovery means writing our own
  lease/heartbeat columns.
- **Redis Streams + a consumer group.**

## Decision
Redis Streams (`src/saferun/queue/streams.py`, ~100 lines). Redis is already
needed for rate limits, live output and locks.

- `XADD saferun:runs * kind run run_id <uuid>`; `MAXLEN ~ 100000`.
- `XREADGROUP GROUP workers <worker_id> COUNT 1 BLOCK 2000 ... >`: each message goes
  to one consumer and waits in the group's Pending Entries List (PEL) until `XACK`.
- A worker reads only when one of its `WORKER_CONCURRENCY` slots is free, so it
  never holds a job it cannot start.
- Every 30 s each worker runs `XAUTOCLAIM ... min_idle 120000` and applies the
  recovery rules of SPEC 8.5 (ADR 0009).

## Consequences
- At-least-once delivery, with recovery measured in the chaos test: a run whose
  worker was SIGKILLed was reclaimed ~122 s later (the 120 s min-idle plus the
  30 s scan interval) and finished on attempt 2.
- Recovery is deliberately slow: `min_idle` must exceed the longest run (60 s) plus
  margin, or a healthy worker's job could be stolen. Heartbeats (TTL 15 s) protect
  against that too.
- Redis durability matters now: compose runs Redis with `appendonly yes`.
- **Gotcha found while building:** redis-py 8 sets a default `socket_timeout` of
  5 s, so `XREAD BLOCK 5000` raised `TimeoutError` instead of returning "nothing".
  All clients are built by `queue/client.py:make_redis` with a 15 s socket timeout,
  and no SafeRun call blocks longer than `MAX_BLOCK_MS = 5000`. A unit test covers it.
