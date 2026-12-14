# ADR 0011: Warm pool for the default profile

- Status: accepted (Phase 4) · Spec: D11

## Context
Creating a container is most of a short run's latency. Measured on this machine
(Docker Desktop, runc) through the API: cold `sandbox_start` median **3,946 ms /
4,196 ms** in two runs of the Phase 4 test, while executing `print()` takes
~100 ms.

## Options
- Always cold-start: simple, slow.
- Snapshot/restore (CRIU, Firecracker snapshots): fastest, far more complex.
- **A pool of pre-started, idle sandboxes.**

## Decision
Each worker keeps `POOL_TARGET_SIZE` (default 4) idle sandboxes
(`sandbox/pool.py`):

- Only the **default profile** (256 MB, 0.5 CPU, 64 pids, network `none`).
  Limits are fixed when a container is created, so any other profile, every
  session and every `allowlist` run gets a cold sandbox.
- **Single-use.** `acquire()` pops the oldest sandbox, checks it is still running
  (one inspect), and hands it to the run. It is destroyed afterwards and never
  returns to the pool, so one run can never see another's files, `/tmp`, env or
  processes (attack 17 tests all four).
- Refill in the background, at most 2 creates at a time; back off after a failed
  create (no hot loop if Docker is down).
- Recycle sandboxes idle longer than `POOL_MAX_IDLE_SECONDS` (600).
- On SIGTERM the worker destroys its idle sandboxes. If a worker dies without
  that, the reaper removes pool sandboxes whose worker has no heartbeat (chaos
  test: gone within ~26 s).
- Metrics: `saferun_pool_size`, `saferun_pool_hits_total`, `saferun_pool_misses_total`.

## Consequences
- Measured: warm `sandbox_start` median **5–6 ms** vs cold **3.9–4.2 s**; whole run
  (`total`) median **383–460 ms** vs **4.3–4.5 s**. All numbers are from
  `tests/integration/test_pool_sessions.py::test_warm_start_is_much_faster_than_cold`
  on the machine in `docs/BENCHMARKS.md`.
- Idle sandboxes cost memory: 2 workers × 4 sandboxes of `sleep infinity` (a few
  MB each in practice; limits are maxima, not reservations).
- A burst larger than the pool falls back to cold starts (counted as misses), and
  the pool refills at the speed of Docker.
- Pool sandboxes carry the label `saferun.kind=pool` for life (labels cannot be
  changed), so a run on a warm sandbox is not findable by `saferun.run_id`. The
  reaper's pool rules (dead owner, too old) cover them.
