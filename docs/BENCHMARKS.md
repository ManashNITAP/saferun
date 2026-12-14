# Benchmarks

Every number on this page comes from a real run recorded in
[`docs/benchmarks/`](benchmarks/) (every sample is in the JSON files). The table is
printed by `python scripts/bench.py --report docs/benchmarks` from those files;
nothing is typed in by hand, rounded by eye or estimated.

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
runsc) **could not be measured on this machine**: Docker Desktop does not support
adding the `runsc` runtime (ADR 0033). The script, the stack and the tests support
`SAFERUN_RUNTIME=runsc`; on a Linux host follow [`SETUP.md`](SETUP.md) section 3,
then run the same command.

What to expect, and why: gVisor intercepts every system call and handles it in its
user-space kernel (the Sentry). The CPU-bound case makes few system calls and
should change little. The 5,000-file case makes tens of thousands and is where the
overhead should show. Container start is also expected to be slower (the Sentry
starts per sandbox). These are expectations from how gVisor works, not
measurements.

