# SafeRun architecture

SafeRun takes Python code from an AI agent over HTTP, runs it in a fresh,
locked-down container, and returns stdout, stderr, the exit code and any files the
code wrote to `/workspace/out/`. This page explains the parts, how a request flows
through them, and why. Decisions are recorded in [`adr/`](adr/README.md); the
security view is in [`THREAT_MODEL.md`](THREAT_MODEL.md).

## 1. Components

```mermaid
flowchart LR
    C[Agent / MCP client / API client] -->|HTTP + API key| A[API server<br/>FastAPI, no Docker access]
    A -->|runs, keys, sessions| P[(PostgreSQL<br/>source of truth)]
    A -->|enqueue run_id<br/>rate limits, slots, locks| R[(Redis<br/>Streams + Lua)]
    W[Workers x2<br/>asyncio] -->|XREADGROUP| R
    W -->|claim / final write| P
    W -->|Docker API via socket| D[Docker Engine]
    D --> S1[One-shot sandbox]
    D --> S2[Warm pool<br/>idle sandboxes]
    D --> S3[Session sandbox]
    S4[Allowlist sandbox] -->|per-run internal network| X[Squid proxy] --> I[(Allowlisted<br/>domains)]
    W -->|live output chunks| R
    A -->|WebSocket replay + live| C
    W -->|output files| B[(Blob store<br/>local volume)]
    M[Prometheus + Grafana] -->|scrape /metrics| A
    M -->|scrape :9101| W
```

| Component | Code | Does | Docker access |
|---|---|---|---|
| API server | `src/saferun/api/` | auth, validation, rate limits, concurrency slots, run rows, enqueue, results, files, WebSocket, `/metrics` | **no** |
| Worker (N replicas) | `src/saferun/worker/` | consume jobs, warm pool, sessions, allowlist networks, execute runs, collect output, final DB write, recovery, reaper | yes (socket) |
| Sandbox driver | `src/saferun/sandbox/` | the `SandboxRuntime` interface and its Docker implementation (runc or runsc) | (used by the worker) |
| PostgreSQL | `src/saferun/db/` | `api_keys`, `runs`, `sessions`, `run_files` | no |
| Redis | `src/saferun/queue/` | job stream, live logs, token buckets, slots, locks, heartbeats | no |
| Squid proxy | `proxy/` | the only way out in allowlist mode | no |
| Blob store | `src/saferun/storage/` | output files on a volume, behind an interface | no |
| MCP server | `mcp_server/` | SafeRun as MCP tools, via the HTTP API | no |
| Demo agent | `agent_demo/` | an LLM loop with a `run_python` tool, via the HTTP API | no |

Why the API has no Docker access: the Docker socket is root on the host. Keeping it
out of the internet-facing process means a bug in request handling cannot start
containers (ADR 0005, 0020).

## 2. Lifecycle of a one-shot run

```mermaid
sequenceDiagram
    participant C as Client
    participant A as API
    participant P as Postgres
    participant R as Redis
    participant W as Worker
    participant D as Docker
    C->>A: POST /v1/runs {code, files, limits, wait}
    A->>A: auth (SHA-256 key lookup), validate
    A->>R: token bucket (Lua) - 429 if empty
    A->>R: concurrency slot (Lua) - 429 if full
    A->>P: INSERT run (queued) + input files (idempotency key unique)
    A->>R: XADD saferun:runs {run_id}
    A-->>C: 202 {run_id}, or the result if wait=true
    W->>R: XREADGROUP (only when a worker slot is free)
    W->>P: UPDATE status=running WHERE status=queued
    W->>D: take a warm sandbox, or create one (cold)
    W->>D: exec tar -x (input files over stdin)
    W->>D: exec timeout -s KILL N python main.py (stream output)
    W->>R: XADD run:{id}:log (live chunks)
    W->>D: exec tar -c out/ (capped) - extract with filter="data"
    W->>R: release slot (and session lock)
    W->>P: UPDATE final status WHERE status=running AND worker_id=me
    W->>R: end event on run:{id}:log
    W->>R: XACK (the worker slot is free again)
    W->>D: destroy sandbox, in the background (ADR 0036)
    C->>A: GET /v1/runs/{id} or WebSocket /v1/runs/{id}/stream
```

Details that matter:

- **Two timeouts** (ADR 0013): `timeout -s KILL` inside the sandbox ends the code
  at `timeout_s`; a watchdog in the worker kills the container at
  `timeout_s + 5 s` in case the inner one cannot (e.g. a frozen container).
- **Status** comes from the exit code, the watchdog, and the cgroup's
  `memory.events` (`oom_kill` count before vs after, ADR 0028): `succeeded`,
  `failed` (non-zero exit), `timed_out`, `killed` (OOM), `error` (our fault),
  `cancelled`. Under gVisor an OOM or a fork bomb stops the whole sandbox; the
  runner then reads the container's state from Docker and reports `killed` with
  `oom_killed` or `sandbox_died` (ADR 0037).
- **The slot is released before the final write**, so a client that sees the result
  can immediately submit the next run without a spurious 429 (ADR 0034).
- **Teardown is off the critical path** (ADR 0036): removing a container takes
  seconds on Docker Desktop, so it runs in a background queue (8 at a time per
  worker) instead of holding the worker slot.
- **Cancel** sets a Redis flag; the worker kills the container (`docker kill`,
  sub-second, instead of removing it first).

## 3. Queue semantics (Redis Streams, ADR 0006, 0007, 0009)

- One stream `saferun:runs`, one consumer group `workers`. Each job carries only a
  `run_id` (and a kind for session jobs); the run itself is in Postgres.
- A job is **acked after** the final status is in Postgres: **at-least-once**. A
  crash before the ack leaves the job in the Pending Entries List.
- Duplicates are harmless because every state change is a conditional `UPDATE`:
  only one worker can move a run from `queued` to `running`, and only the owner can
  write the final status.
- **Heartbeats**: each worker sets `saferun:worker:<id>` with a 15 s expiry every
  5 s. Recovery (every 30 s, `XAUTOCLAIM` of jobs idle > 120 s) checks the owner's
  heartbeat: alive means "slow, leave it"; dead means retry a one-shot run once
  (`attempt` < 2), otherwise mark it `error / worker_lost`. Session runs are never
  retried (the session's state is gone with its container).

Redis keys:

| Key | Type | Purpose |
|---|---|---|
| `saferun:runs` | stream | the job queue |
| `run:{id}:log` | stream | live output; replayed by the WebSocket; TTL after the end |
| `saferun:rate:{key_id}` | hash | token bucket |
| `saferun:active:{key_id}` | set | concurrency slots (run ids) |
| `saferun:session:{id}:lock` | string | one run at a time per session |
| `saferun:cancel:{run_id}` | string | cancel flag |
| `saferun:worker:{id}` | string, 15 s TTL | heartbeat |
| `saferun:allowlist:slots` | sorted set | cap on concurrent allowlist runs |
| `saferun:reaper` | string, 25 s TTL, renewed before every removal | one reaper pass at a time |

## 4. Where sandboxes come from

The worker picks, in this order:

1. **Session** (`session_id` set): the session's long-lived container, after
   re-claiming the session lock (ADR 0029).
2. **Allowlist** (`network="allowlist"`): a semaphore slot, a new internal network
   `saferun-run-<hex>` with no host address, the proxy connected to it, and a cold
   container with `HTTP(S)_PROXY` set (ADR 0014, 0015, 0035).
3. **Warm pool**: default profile (256 MB, 0.5 CPU, 64 PIDs, no network) runs take
   a pre-created container from the worker's pool (default 4 per worker). Pool
   containers are **single-use**: destroyed after the run, never returned
   (ADR 0010, 0011).
4. **Cold**: anything else creates a container on demand.

Measured on the development machine (Docker Desktop): getting a warm sandbox takes
milliseconds, a cold one about 4 seconds. Numbers are in
[`BENCHMARKS.md`](BENCHMARKS.md).

## 5. Sessions

`POST /v1/sessions` inserts a `starting` row and enqueues `session_create`; a worker
creates the container and marks it `active` (the API polls for up to 30 s). Runs in
a session execute in that container one at a time (a Redis lock; a second
concurrent run gets 409). Sessions close on `DELETE`, after `idle_timeout_s`, or
after one hour; the reaper destroys their containers.

## 6. Reaper (any worker, one at a time)

Every 30 s the worker that wins `saferun:reaper` removes: containers of dead
workers (pool and run), containers of runs that finished more than 120 s ago (until
then they belong to their worker's teardown queue, ADR 0036), containers of closed
or expired sessions, unused `saferun-run-*` networks, concurrency slots of finished
runs (a slot whose run row does not exist yet gets one pass of grace: the API takes
the slot just before it commits the row), and consumer-group entries of dead
workers. Every rule checks a source of
truth (a heartbeat or a database row) before deleting. The pass renews its lock
before every removal and stops if another worker holds it: under load one removal
can take seconds, and a pass that outlived a fixed 25 s lock once ran side by side
with another worker's pass (docs/BENCHMARKS.md, load tests).

## 7. Observability (ADR 0023)

- JSON logs (structlog) with `run_id`, `session_id`, `worker_id`, `api_key_prefix`;
  never code, file contents or full keys.
- Prometheus metrics: `saferun_runs_total{status,runtime,start_kind,network}`,
  `saferun_run_duration_seconds`, `saferun_sandbox_start_seconds{kind}`,
  `saferun_queue_wait_seconds`, `saferun_active_sandboxes`, `saferun_pool_size`,
  `saferun_output_truncated_total`, `saferun_rate_limited_total{reason}`,
  `saferun_reaper_cleaned_total{kind}`.
- Grafana dashboard provisioned from `deploy/grafana/dashboards/saferun.json`
  (`docker compose --profile observability up -d`).

## 8. Deployment (compose)

| Service | Network | Published |
|---|---|---|
| api | backend | 127.0.0.1:8000 |
| worker x2 | backend (+ Docker socket) | metrics :9101 inside the network only |
| postgres, redis | backend | 127.0.0.1:55432, 127.0.0.1:56379 |
| proxy | egress (+ one internal network per allowlist run) | no |
| prometheus, grafana (profile) | backend | 127.0.0.1:9090, 127.0.0.1:3000 |
| tests (profile) | backend (+ Docker socket) | no |

On Windows the worker and the tests run in Linux containers because the Docker
named pipe cannot half-close a connection, which the file upload needs (ADR 0027).
