# Benchmarks

Every number on this page comes from a real run recorded in
[`docs/benchmarks/`](benchmarks/). The benchmark table is printed by
`python scripts/bench.py --report docs/benchmarks` from the JSON files (every sample
is in them). The load-test tables are copied from the Locust CSVs in the same folder
and from SQL percentiles over the `runs` table for each test's time window; nothing
is estimated.

## Machine

A Windows 11 laptop: AMD Ryzen 7 5800H (8 cores / 16 threads), 15.4 GB RAM.
Docker Desktop 29.9.2 runs the engine in a WSL2 VM (kernel 6.18 "microsoft-standard-WSL2",
cgroup v2) that sees 16 CPUs and 7.4 GiB. Everything (API, 2 workers, Postgres,
Redis, proxy, Prometheus, Grafana, the benchmark client) ran on this one machine.
Absolute numbers describe this laptop and Docker Desktop's VM; a Linux server with
Docker Engine is expected to be faster, especially for container creation.

## Method (SPEC 9.6)

`scripts/bench.py` talks to the running stack through the public API, one request
at a time, 30 iterations per case, cases one after another:

| Case | What is measured | Where the time comes from |
|---|---|---|
| sandbox start, warm | `timings_ms.sandbox_start` reported by the worker, default-profile runs served from the pool | taking an already running container from the pool |
| sandbox start, cold | the same, for runs with `memory_mb=512` (the pool only holds the default profile) | `docker create` + `docker start` of a hardened container |
| end to end, warm | the client's wall-clock time of `POST /v1/runs` with `wait=true`, `print('hello')` | HTTP, auth, queue, claim, warm sandbox, file upload, exec, output collection, final write |
| CPU-bound | `timings_ms.exec` of a pure-Python prime sieve (5 x primes below 2,000,000), default profile (**0.5 CPU**) | computation under the CPU quota |
| syscall-heavy | `timings_ms.exec` of creating, reading and deleting 5,000 small files in `/workspace` (tmpfs) | ~15,000 file operations, each several system calls |

- Percentiles are **nearest-rank**: p95 of 30 samples is the 29th-smallest observed
  value, never an interpolation.
- Before each warm iteration the script waits until the pools hold at least 3
  sandboxes. With 2 workers, a run can still land on a worker whose own pool is
  empty; such runs are **not** counted as warm (they are reported as fallbacks).
- The CPU and syscall cases measure `exec` only, so container start does not mix in.

## Results

From [`benchmarks/results-runc.json`](benchmarks/results-runc.json) (30 requests
per case; 5 of the 30 warm requests landed on a worker whose pool was empty and
were served cold, so the warm rows have n=25):

| case | runc p50 | runc p95 | runsc p50 | runsc p95 |
|---|---|---|---|---|
| sandbox start, warm (pool) | 6 ms | 11 ms | not measured | not measured |
| sandbox start, cold | 4,204 ms | 4,868 ms | not measured | not measured |
| end to end `POST /v1/runs?wait=true`, hello world, warm | 631 ms | 1,282 ms | not measured | not measured |
| CPU-bound: prime sieve (exec) | 201 ms | 302 ms | not measured | not measured |
| syscall-heavy: 5,000 files (exec) | 548 ms | 656 ms | not measured | not measured |

runc: n=30 per case, measured 2026-12-14T11:22:05Z, AMD Ryzen 7 5800H with Radeon Graphics, 16 CPUs / 7.4 GiB visible to Docker, Docker Desktop, kernel 6.18.58.1-microsoft-standard-WSL2, Docker 29.9.2; Windows 11 laptop, AMD Ryzen 7 5800H, 15.4 GB RAM; Docker Desktop 29.9.2 (WSL2 VM)

Reading it:

- **Warm vs cold start: 6 ms vs 4,204 ms (p50).**
  The pool moves the expensive part (`docker create` + `start` of a hardened
  container, about 4 s on Docker Desktop) out of the request. Pool sandboxes are
  still used once and destroyed.
- **End to end, warm: 631 ms p50.** The median server-side
  phases of those runs: queue wait 124 ms, sandbox start
  6 ms, exec 74 ms, total 470 ms; the rest is HTTP,
  the `wait=true` hand-off and the client. Every run's phases are in the JSON.
- **CPU-bound** runs under the default profile's 0.5 CPU quota.
- **Syscall-heavy**: 5,000 files on tmpfs in about half a second under runc.

### A bug the benchmark found (ADR 0036)

The first two runs (kept in [`benchmarks/history/`](benchmarks/history/)) had warm
end-to-end outliers of 6-7 s whose sandbox start and exec were fast: the time was
queue wait. A worker kept its slot until `docker rm -f` finished (seconds on Docker
Desktop), so cleanups filled the slots. Teardown now runs in the background. Queue
wait of all runs created during one benchmark pass (121 runs each, from the
`runs` table):

| | p50 | p95 | max |
|---|---|---|---|
| before (11:08Z run) | 126 ms | 3,941 ms | 7,121 ms |
| after (11:22Z run) | 113 ms | 333 ms | 1,223 ms |

Run-to-run variance on this laptop is visible in the history files: for example,
the cold-start p50 was 5,072 ms, 3,783 ms and 4,204 ms in three runs
on the same day.

## runc vs gVisor (runsc)

The comparison SPEC 9.6 asks for (cold start, CPU-bound and syscall-heavy, runc vs
runsc) **could not be measured on the laptop**: Docker Desktop does not support
adding the `runsc` runtime (ADR 0033). It was measured on a GitHub Actions runner
instead, where the CI workflow installs gVisor and benchmarks both runtimes on the
same machine, one after the other. To reproduce it on your own Linux host, follow
[`SETUP.md`](SETUP.md) section 3, then run the same command.

What we expected, before measuring: gVisor intercepts every system call and handles
it in its user-space kernel (the Sentry). The CPU-bound case makes few system calls
and should change little. The 5,000-file case makes tens of thousands and is where
the overhead should show. Container start should also be slower (the Sentry starts
per sandbox).

### Results on a GitHub runner (CI)

From [`benchmarks/ci/`](benchmarks/ci/) (the `bench-ci-runsc` artifact of CI run
[49317260686](https://github.com/ManashNITAP/saferun/actions/runs/49317260686),
job "stack tests (runsc)": the stack ran on runsc, then was restarted on runc on the
same runner). Printed by `python scripts/bench.py --report docs/benchmarks/ci`. No
warm iteration fell back to a cold start in either run, so every row has n=30.

| case | runc p50 | runc p95 | runsc p50 | runsc p95 |
|---|---|---|---|---|
| sandbox start, warm (pool) | 2 ms | 3 ms | 2 ms | 4 ms |
| sandbox start, cold | 93 ms | 102 ms | 98 ms | 111 ms |
| end to end `POST /v1/runs?wait=true`, hello world, warm | 174 ms | 193 ms | 177 ms | 206 ms |
| CPU-bound: prime sieve (exec) | 157 ms | 191 ms | 199 ms | 237 ms |
| syscall-heavy: 5,000 files (exec) | 458 ms | 486 ms | 1,764 ms | 1,818 ms |

runc: n=30 per case, measured 2026-12-14T15:15:04Z, AMD EPYC 9V74 80-Core Processor, 4 CPUs / 15.6 GiB visible to Docker, Ubuntu 24.04.5 LTS, kernel 7.0.0-1020-azure, Docker 28.0.4; GitHub Actions ubuntu-24.04 runner

runsc: n=30 per case, measured 2026-12-14T15:13:37Z, AMD EPYC 9V74 80-Core Processor, 4 CPUs / 15.6 GiB visible to Docker, Ubuntu 24.04.5 LTS, kernel 7.0.0-1020-azure, Docker 28.0.4; GitHub Actions ubuntu-24.04 runner

Reading it (p50, runsc vs runc):

- **Syscall-heavy: 1,764 ms vs 458 ms, about 3.9 times slower.** This is where
  gVisor's cost is: every file operation is handled by the Sentry instead of the
  host kernel.
- **CPU-bound: 199 ms vs 157 ms, about 27% slower.** More than "little". We did not
  investigate why; one likely contributor is that the sieve allocates large lists,
  and memory faults are also handled by the Sentry. Treat that as a hypothesis.
- **Cold start: 98 ms vs 93 ms.** Much closer than we expected. On this runner both
  are fast, so container creation is not the bottleneck it is on Docker Desktop
  (4,204 ms there, same code).
- **Warm start and warm end to end: no visible difference** (2 ms, 174 vs 177 ms).
  A warm run executes very little code, and the pool hides the start.
- **A repeat run agrees.** CI run
  [49319758863](https://github.com/ManashNITAP/saferun/actions/runs/49319758863)
  (the final code, a fresh runner; files in
  [`benchmarks/ci/repeat-49319758863/`](benchmarks/ci/repeat-49319758863/)) gave,
  p50 runc vs runsc: 5,000 files 451 vs 1,765 ms (about 3.9x), CPU-bound 154 vs
  201 ms (about 31%), cold start 88 vs 90 ms, warm end to end 161 vs 169 ms. Its p95
  values are noisier (runsc cold start p95 199 ms, end to end p95 354 ms), which is
  normal for a shared cloud VM.
- **Limits of this measurement:** two runs per runtime, each on one shared cloud VM
  with 4 CPUs. It shows the size of the effects, not a precise ratio for your
  hardware. The runc rows here and in the laptop table above come from very
  different machines and must not be compared with each other.

## Load tests (Locust, SPEC 9.4)

Same laptop and stack as above (2 workers, `WORKER_CONCURRENCY=4`, warm pool of 4
per worker, runc). Locust ran inside the compose network
([`tests/load/locustfile.py`](../tests/load/locustfile.py)), one scenario at a time,
on 2026-12-14 between 11:50Z and 12:13Z. The raw Locust CSVs are in
[`benchmarks/`](benchmarks/) (`locust-<scenario>_*.csv`). Server-side columns come
from the `runs` table for the runs created in each scenario's time window.

Every run in the throughput scenarios uses `wait=true` with `timeout_s=10`, so the
API holds the request for at most 25 s (`timeout_s` + 15 s) and then answers 202
with the run still in progress. Locust counts that as a failure ("not finished
within the wait"); the run itself keeps going.

| scenario | users | requests | throughput | p50 | p95 | p99 | max | Locust failures | runs that did not succeed (server) |
|---|---|---|---|---|---|---|---|---|---|
| small runs, paced (`WarmSmallRuns`, 0.25/s per user) | 1 | 60 | 0.25 runs/s | 670 ms | 1,800 ms | 1,900 ms | 1,940 ms | 0 | 0 of 60 |
| small runs, paced | 2 | 70 | 0.29 runs/s | 760 ms | 18,000 ms | 25,000 ms | 25,334 ms | 2 (2.9%), wait exceeded | 0 of 71 |
| saturation (`SaturationRuns`, no pause) | 4 | 78 | 0.33 runs/s | 2,000 ms | 26,000 ms | 26,000 ms | 26,437 ms | 28 (36%), wait exceeded | 0 of 82 |
| mixed: half default, half `memory_mb=512` (`MixedColdRuns`) | 2 | 59 | 0.25 runs/s | 1,700 ms | 22,000 ms | 22,733 ms | 22,734 ms | 0 | 0 of 61 |

Locust approximates percentiles (two significant digits above 100 ms); max is exact.

Where the time went, from the `runs` table (ms; p50 / p95):

| scenario | warm runs | cold runs | sandbox start, warm | sandbox start, cold | queue wait (all) |
|---|---|---|---|---|---|
| paced, 1 user | 60 | 0 | 6 / 8 | - | 121 / 822 |
| paced, 2 users | 57 | 14 | 6 / 10 | 16,526 / 30,208 | 136 / 856 (warm), 184 / 662 (cold) |
| saturation, 4 users | 42 | 40 | 5 / 7 | 27,390 / 36,498 | 170 / 389 (warm), 232 / 766 (cold) |
| mixed, 2 users | 31 | 30 | 6 / 7 | 10,894 / 21,114 | 195 / 866 (warm), 194 / 765 (cold) |

**Burst against the rate limiter** (`BurstRateLimited`): 10 users, 2 minutes, one key
limited to 60 runs/min and 5 concurrent runs, `wait=false`.

| response | count | p50 | p95 | p99 | max |
|---|---|---|---|---|---|
| all `POST /v1/runs` (168.8 requests/s) | 20,184 | 5 ms | 18 ms | 65 ms | 1,253 ms |
| 429 `rate_limited` (with `Retry-After`) | 20,007 | 4 ms | 15 ms | 54 ms | 597 ms |
| 429 `concurrency_limited` | 134 | 6 ms | 38 ms | 65 ms | 296 ms |
| 202 accepted | 43 | | | | |

No 5xx and no other errors: every response was a 202 or a 429 with `Retry-After`,
and the server-side runs from the window all succeeded.

Reading it:

- **The ceiling on this laptop is container creation, not the API or the queue.**
  Every run needs a fresh container (sandboxes are single-use, by design). With 1
  user at 0.25 runs/s the pools kept up: 60 of 60 runs were warm and p95 was 1.8 s.
  At 0.5 runs/s requested (2 users) 14 of 71 runs found their worker's pool empty
  and started cold. With no pause (4 users) throughput stopped at 0.33 runs/s, about
  20 runs a minute, and half the runs were cold.
- **Cold starts get slower when many are requested at once.** A single cold start
  takes 4.2 s here (benchmark above). In the saturation run a cold start took 27 s
  (p50), while pool refills, cold run starts and background removals were all in
  flight on the same Docker Desktop engine. About 80 containers were created in
  those 4.4 minutes (40 cold starts, and about 40 pool refills: 42 pool hits while
  the pools went from 6 to 3 idle sandboxes): roughly one every 3.4 s, barely better
  than one at a time. Asking Docker Desktop for more containers in parallel mostly
  makes each one wait longer.
- **Queue wait stayed low** (p95 under 1 s in every scenario): runs were not waiting
  for a worker slot; the slow part was the sandbox start inside the slot.
- **The warm path is unaffected by load.** Warm sandbox start stayed at 5-6 ms p50
  and under 11 ms p95 in every scenario.
- **The limiter holds under a burst.** 168 requests/s got their answer in 5 ms
  (p50) and 65 ms (p99); 99.8% were refused with `Retry-After`. The rate check comes
  first, so a request refused for concurrency has already spent a token: accepted
  runs plus concurrency refusals (43 + 134 = 177) come to about the bucket size plus
  two minutes of refill (60 + 2 x 60 = 180).
- What would raise the ceiling: Docker Engine on Linux instead of Docker Desktop's
  VM (container creation is expected to be much faster there; not measured here),
  more hosts, or keeping containers alive between runs, which SafeRun refuses to do
  for one-shot runs because of cross-run leaks (sessions are the opt-in for reuse).

The Grafana dashboard during the saturation scenario (12:01Z-12:05Z) and the paced
runs before it:

![Grafana dashboard under load](images/grafana-dashboard.png)

### A second bug the load test found: two reapers, one container

The dashboard's "reaper" line climbed during the saturation run, and the worker
logs showed both workers removing the same containers with the reason
`run_finished`. Two causes:

1. The reaper removed the container of any finished run. Under load the owning
   worker's background teardown (ADR 0036) lags by tens of seconds, so the reaper
   raced it, adding `docker rm` calls to an engine that was already the bottleneck.
2. Its Redis lock lasts 25 s. With every removal taking seconds, one pass outlived
   the lock, and the other worker's reaper started a pass of its own.

Fix: a finished run's container and network are left to their (live) worker for
120 s (`TEARDOWN_GRACE_S`), and the reaper renews its lock before every removal and
stops the pass if another worker holds it. Unit tests:
[`tests/unit/test_reaper.py`](../tests/unit/test_reaper.py).

**After the fix**, a 48-minute saturation soak (`SaturationRuns`, 4 users,
12:35Z-13:23Z, CSVs `locust-soak-u4_*`):

| | value |
|---|---|
| runs (server) | 893 in 2,892 s: **0.31 runs/s**, all succeeded |
| warm / cold | 437 / 456 |
| sandbox start p50 / p95, warm | 5 ms / 7 ms |
| sandbox start p50 / p95, cold | 25,980 ms / 37,276 ms |
| queue wait p50 / p95 (all) | 162-221 ms / about 1,000 ms |
| Locust: requests, p50 / p95 / max | 889, 19,000 / 26,000 / 26,602 ms |
| Locust "failures" | 285 (32%), all "not finished within the wait"; 0 runs failed |
| reaper container removals | **0** (before the fix: 51 in the 4.4-minute saturation run, `saferun_reaper_cleaned_total` of both workers) |

So throughput on this laptop holds at about 0.31-0.33 runs/s over 48 minutes as
well as over 4.

The soak showed one more reaper quirk: it reported 18 "stale" concurrency slots,
although every run released its slot. The slot check read the set, then the
database, then removed: a slot released by its worker in between was counted
anyway, and a slot taken by the API a moment before its run row was committed
looked stale (removing it would let a key briefly exceed its limit). Now only real
removals are counted, and a slot with no run row is removed only if it is still
missing on the next pass. In a 5-minute saturation check afterwards the reaper
removed nothing and no slot was left in Redis afterwards; the unit tests cover both
races.

### Leak check (SPEC 9.5)

After the stack was rebuilt with the first reaper fix (12:19Z): the full
integration, attack and chaos suites (85 passed, 2 skipped for runsc), then the
soak. Afterwards:

```text
runs since 12:19:00Z: 1,046 (1,036 succeeded; the rest are the attack and chaos
                      tests' intended kills, timeouts, cancels and one failure)
queued or running:    0
containers with label saferun=1:  8 pool (running)    # target: 4 per worker
saferun-run-* networks:           0
```

Two run containers were still listed in the first seconds after the load stopped
(one `exited`, one `dead`): the background teardown finishing its queue. They were
gone 10 seconds later, before the check above.
