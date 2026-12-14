# ADR 0018: Rate limiting with a token bucket in Lua

- Status: accepted (Phase 3) · Spec: D18

## Context
Each API key has `rate_per_minute` and `max_concurrent`. Several API replicas
must share the limits.

## Options
- In-memory counters: each replica counts alone, so N replicas allow N× the rate.
- Fixed-window counter (`INCR` + `EXPIRE` per minute): allows a double burst at the
  window edge (end of one minute + start of the next).
- **Token bucket in Redis, as a Lua script.**

## Decision
`queue/lua.py:TOKEN_BUCKET`. Capacity = `rate_per_minute` tokens; the bucket refills
continuously at `rate_per_minute / 60` per second. Each `POST /v1/runs` takes one
token. When it is empty, the API answers **429 `rate_limited`** with
`Retry-After` = time until the next token. Lua runs atomically inside Redis, so
the read-refill-take step cannot race between replicas. The script uses Redis's
own clock (`TIME`), so API hosts with skewed clocks agree.

Concurrency uses a second script (`ACQUIRE_SLOT`): `SCARD` and `SADD` on
`saferun:active:<key_id>` in one atomic step (ADR 0034).

## Consequences
- Bursts up to `rate_per_minute` are allowed, then an even rate. Tests: unit tests
  with a fixed clock (burst, refill, cap after idle); 100 concurrent requests
  against a 10-token bucket let exactly 10 through; an integration test gets 429
  with `Retry-After` between 1 and 20 s for a 3/min key.
- Rate checks happen before the idempotency replay, so retries count toward the
  limit (simple and conservative).
- Redis down means no admission: the API returns 503 rather than running unlimited.
