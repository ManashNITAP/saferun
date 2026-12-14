# ADR 0034: Per-key concurrency slots taken by the API

- Status: accepted (Phase 3; session locks join in Phase 4) · New decision while building

## Context
SPEC 8.13 describes a set `saferun:active:<key_id>`: "add on start, remove on
finish". If "start" means "when a worker starts it", a client could still queue
thousands of runs and fill the shared queue, delaying every other tenant. The
limit would protect the workers but not the queue.

## Decision
The **API** adds the run id to the key's active set at admission (atomic Lua:
`SISMEMBER` / `SCARD` / `SADD`). Over the limit gives **429 `concurrency_limited`**
with `Retry-After: 1`. The slot is released when the run reaches a terminal state:
by the worker after it writes the result, by the API when a queued run is
cancelled or enqueueing fails, and by recovery when it marks `worker_lost`.
`max_concurrent` therefore means "runs queued *or* running at once".

## Consequences
- One tenant cannot flood the queue. Fairness between tenants comes for free.
- A slot can leak if a process dies between the terminal DB write and `SREM`. The
  reaper (Phase 4) removes set members whose runs are terminal. Tests assert the
  set is empty after 50 concurrent runs and after a cancel.
- Phase 4 adds a per-session lock (`SET NX` + compare-and-delete release) so only
  one run uses a session at a time (409 otherwise).
