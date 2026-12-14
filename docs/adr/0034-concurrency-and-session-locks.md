# ADR 0034: Per-key concurrency slots and session locks taken by the API

- Status: accepted (Phase 3; session locks added in Phase 4) · New decision while building

## Context
SPEC 8.13 describes a set `saferun:active:<key_id>`: "add on start, remove on
finish". If "start" means "when a worker starts it", a client could still queue
thousands of runs and fill the shared queue, delaying every other tenant. The
limit would protect the workers but not the queue.

## Decision
The **API** adds the run id to the key's active set at admission (atomic Lua:
`SISMEMBER` / `SCARD` / `SADD`). Over the limit gives **429 `concurrency_limited`**
with `Retry-After: 1`. The slot is released when execution is over: by the
worker right *before* it writes the final status (so a client that reacts to the
result at once is not refused, which was a real race found in Phase 4), by the
API when a queued run is cancelled or enqueueing fails, and by recovery when it
marks `worker_lost`. `max_concurrent` therefore means "runs queued *or* running
at once".

## Consequences
- One tenant cannot flood the queue. Fairness between tenants comes for free.
- A slot can leak if a process dies between the terminal DB write and `SREM`. The
  reaper (Phase 4) removes set members whose runs are terminal. Tests assert the
  set is empty after 50 concurrent runs and after a cancel.
- **Session lock (Phase 4).** A run on a session takes
  `saferun:session:<id>:lock` = its run id with `SET NX EX (timeout_s + 600)` at
  admission; a second run gets **409 `session_busy`**. The expiry covers queue
  time. When the worker starts the run it calls `claim_lock` (Lua: extend if ours,
  take if free, refuse if someone else's) and extends it to the run's own
  deadline, so even an expired-and-retaken lock cannot let two runs share a
  session. It is released with compare-and-delete (only by its owner), before
  the final status is written, and by recovery and cancel paths.
