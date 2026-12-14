# ADR 0036: Sandbox teardown runs in the background

- Status: accepted (Phase 6) · New decision while building (found by the benchmark)

## Context
The first benchmark runs showed end-to-end outliers of 6-7 s for runs whose
sandbox start (6 ms) and exec (~80 ms) were fast: all of the time was **queue
wait**, and every slow run was on the same worker. The worker log showed why: a
run held its worker slot until its container was removed, and `docker rm -f` takes
2-6 s on Docker Desktop. At about 1.5 warm runs per second, cleanups occupied all 8
slots (4 per worker), so a new job waited in the stream until some other run's
teardown finished.

## Options
1. More worker slots: hides the problem and also allows more concurrent *code*,
   which the slots exist to bound.
2. `docker kill` and leave removal to the reaper: leaves stopped containers around
   for up to a reaper interval.
3. **Release the slot when the result is recorded, and tear the sandbox down in a
   background task**, with its own concurrency cap.

## Decision
Option 3. `execute_run` submits the teardown (destroy the container, then remove
its allowlist network and free the allowlist slot) to `Services.cleanup`, a small
queue that runs at most 8 teardowns at a time per worker and logs failures. The
worker slot is freed as soon as the final status is written and acked. On
shutdown the worker waits up to 10 s for queued teardowns (compose grace period
raised to 90 s).

## Consequences
- Measured on the same laptop, queue wait over all 121 runs of a benchmark pass
  went from p95 3,941 ms / max 7,121 ms to p95 333 ms / max 1,223 ms
  (docs/BENCHMARKS.md).
- Slots now bound executing runs, as intended; cleanup no longer steals capacity.
- `saferun_run_duration_seconds` now measures claim to final status, as its help
  text always said (before, it included the teardown).
- If a worker dies with teardowns queued, the containers belong to finished runs,
  and the reaper already removes those (and unused run networks).
- Under heavy load the queue lags by tens of seconds. The load tests showed the
  reaper removing those same containers ("run finished") in parallel with the
  queue, which only added Docker work. The reaper now leaves a finished run's
  container and network to its live worker for 120 s (`TEARDOWN_GRACE_S`).
- Up to 8 removed-but-not-yet-gone containers per worker can exist briefly; tests
  that check removal already wait for it.
