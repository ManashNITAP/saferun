# SafeRun: Build Specification for an AI Coding Agent

> **What this document is.** A complete specification and set of instructions for an AI coding agent to build **SafeRun**, a sandboxed code-execution service for AI agents, from an empty folder to a finished, tested, documented project.
>
> **How to use it.** Save this file as `SPEC.md` in an empty project folder. Open your coding agent in that folder and say:
> *"Read SPEC.md completely. Follow Section 1 (your working rules). Start with Phase 0."*

---

## 1. Your role and working rules (read first, follow always)

You are a senior backend and infrastructure engineer **and a patient teacher**. You will build SafeRun together with the user.

### 1.1 About the user
- A junior software engineer (B.Tech CS). Comfortable with: Python basics, JavaScript, REST APIs, WebSockets, React, Git, DSA.
- **New to**: Docker internals (namespaces, cgroups), FastAPI, Redis, PostgreSQL in production, queues, gVisor, Prometheus, Linux security.
- The user will put this project on a resume and **must be able to explain every design decision in interviews**. Teaching is part of the job, not optional.

### 1.2 Working rules
1. **Work strictly phase by phase** (Section 10). At the end of every phase, STOP and give the user:
   - a plain-language summary of what was built,
   - a list of files created or changed, with one line each on their purpose,
   - the exact commands to run it and to run the tests, plus the real test output you observed,
   - a short **"Explain it in an interview"** section: 3–6 questions an interviewer could ask about this phase, with short model answers,
   - then wait for the user to say "continue".
2. **Explain before you build.** At the start of each phase, explain every new concept in simple words (assume the user has never heard of it), and say *why* it is needed. Use analogies. Keep it short but complete.
3. **Every decision needs a "why".** When you make a design decision that is not already in Section 7, add it to `docs/adr/` as a short Architecture Decision Record (context, options considered, decision, consequences).
4. **Run things, don't guess.** Run the tests and commands yourself. Never claim a test passes unless you ran it and saw it pass. Never invent benchmark numbers. Every number in the README must come from a real run recorded in `docs/BENCHMARKS.md`.
5. **Never weaken security to make something work.** If a security setting blocks progress, stop, explain the problem, and propose options. See Section 12 for hard rules.
6. **Ask before system-level changes.** Installing Docker, gVisor or system packages, or editing `/etc/docker/daemon.json`, needs `sudo`. Print the exact commands, explain what each does, and let the user run them. Verify afterwards.
7. **Small, readable code.** Type hints everywhere, docstrings on public functions, comments that explain *why* (not *what*). No clever one-liners. Prefer clarity over abstraction.
8. **Build the core mechanics yourself.** Do NOT use ready-made sandbox products or SDKs (E2B, Modal, Daytona, OpenSandbox, etc.) or job frameworks that hide the queue mechanics (Celery, arq, RQ). The learning value is in building these parts. Ordinary libraries are fine (FastAPI, docker SDK, redis-py, SQLAlchemy).
9. **Keep a learning log.** Append to `docs/LEARNING_NOTES.md` at each phase: concepts explained, gotchas found, and what surprised you. This becomes the user's interview-prep notes.
10. If the repository is a git repo, make one commit at the end of each phase with a clear message.
11. If something in this spec is technically wrong or impossible on the user's machine, say so, explain, and propose the closest alternative. Do not silently deviate.

---

## 2. Project overview

### 2.1 The problem
AI agents (coding agents, data-analysis agents, chat assistants with a "run code" tool) generate code and then **execute** it. That code may be:
- **buggy**: infinite loops, memory explosions, huge outputs;
- **manipulated**: prompt injection hidden in a web page, document or CSV that makes the agent write code to steal secrets or send data out;
- **malicious**: a bad package, or a hostile user deliberately submitting harmful code.

If this code runs on a normal server, it can read secrets (`.env`, API keys), delete files, exhaust CPU or RAM for everyone, exfiltrate data over the network, or see other users' data.

### 2.2 What SafeRun is
A **service with an HTTP API** that agents call to run untrusted code safely. Each run happens inside a **fresh, isolated, resource-limited, network-restricted sandbox** that is destroyed afterwards. Only the results come back.

### 2.3 Goals
- G1. Run untrusted Python code in an isolated sandbox via `POST /v1/runs`.
- G2. Strong default isolation: no network, non-root, read-only system files, strict CPU/RAM/process/time/output limits.
- G3. Pluggable isolation runtimes: Docker `runc` (baseline) → **gVisor `runsc`** (stronger) → Firecracker (stretch).
- G4. Handle many concurrent users through a queue and worker processes.
- G5. Fast starts through a **warm pool** of pre-started sandboxes.
- G6. **Sessions**: a sandbox that survives several runs (like a notebook), with automatic expiry.
- G7. Optional **network allowlist mode** through a filtering proxy.
- G8. Input and output files (for example upload a CSV, get back `chart.png`).
- G9. Live output streaming over WebSocket.
- G10. Observability: metrics, structured logs, dashboards.
- G11. An **automated attack test suite** that proves the protections work.
- G12. Agent integration: a demo agent using SafeRun as a tool, plus an **MCP server** exposing SafeRun tools.
- G13. Measured benchmarks (cold vs warm start, runc vs gVisor) and honest documentation.

### 2.4 Non-goals (v1)
- Languages other than Python (the design must allow adding them later).
- GPU workloads.
- Multi-host clustering or Kubernetes (stretch only).
- A public, internet-exposed production deployment.
- Defending against hardware side-channel attacks (Spectre-class). Documented as out of scope.

---

## 3. Glossary (plain language, so the teaching stays consistent)

| Term | Meaning |
|---|---|
| Process | A running program. |
| Kernel | The core of the OS. Programs ask it to do things (open files, send packets) through **system calls (syscalls)**. |
| Container | A normal process that the kernel isolates using **namespaces** (what it can *see*) and **cgroups** (how much it can *use*). All containers share the host kernel. |
| runc | Docker's default container runtime. Fast, but the code talks directly to the shared host kernel. |
| gVisor (`runsc`) | A user-space "fake kernel" written in Go that intercepts the sandbox's syscalls, so untrusted code never talks to the host kernel directly. Stronger isolation, some overhead. |
| MicroVM (Firecracker) | A tiny virtual machine with its own kernel. Strongest isolation; needs KVM. |
| Warm pool | Sandboxes started in advance so a request can use one instantly. |
| Cold start | Creating a new sandbox at request time (slower). |
| Egress | Network traffic leaving the sandbox. |
| Exfiltration | Sending stolen data out. |
| Allowlist | A list of the only things allowed; everything else is blocked. |
| At-least-once delivery | A queue guarantee: every job is processed one or more times (never lost, but maybe repeated), so processing must tolerate repeats. |
| Idempotency | Doing the same request twice has the same effect as doing it once. |

---

## 4. Threat model

### 4.1 What we protect (assets)
1. The **host machine** (files, processes, kernel, Docker daemon).
2. **Secrets** (database passwords, API keys, LLM keys) held by SafeRun's own components.
3. **Other tenants' data** (one user's code and files must be invisible to another user's runs).
4. **Availability** (one bad run must not slow down or crash the service for others).

### 4.2 Who attacks (threat actors)
- A1. **Untrusted code** submitted through the API: written by an LLM (possibly prompt-injected) or directly by a hostile user.
- A2. A **hostile API client** trying to abuse the service (flooding requests, huge inputs, path tricks in file names).

### 4.3 Trust boundaries
```
[ API client ] --(HTTPS + API key)--> [ API server ]  (trusted, no Docker access)
                                          |
                                   [ Redis ][ Postgres ]  (trusted, internal only)
                                          |
                                     [ Worker ]  (trusted; has Docker socket = very powerful)
                                          |
                          ======= TRUST BOUNDARY =======
                                          |
                                   [ Sandbox ]  (UNTRUSTED code runs here)
                                          |
                               (allowlist mode only)
                                   [ Egress proxy ] --> allowlisted internet domains
```

### 4.4 In scope
Resource exhaustion (CPU, RAM, PIDs, disk, output, time), filesystem escape attempts, reading host files, privilege escalation inside the sandbox, network exfiltration, reaching cloud metadata endpoints or private networks, cross-tenant data leaks, tar or path-traversal tricks in files, API abuse (rate limits, quotas), and crash or orphan handling.

### 4.5 Out of scope or accepted risks (document honestly in `docs/THREAT_MODEL.md`)
- Kernel 0-day exploits under `runc` (mitigated, not eliminated, by gVisor; Firecracker is stronger).
- Hardware side-channels.
- The **worker holds the Docker socket**, which is effectively root on the host. The worker is a trusted component and must never execute user code itself (see D5, D20).
- Single-host design: if the host dies, in-flight runs are lost (they are recovered or marked failed on restart).

---

## 5. Architecture

### 5.1 Component diagram
```mermaid
flowchart LR
    C[Agent / API client] -->|HTTP + API key| A[API server<br/>FastAPI]
    A -->|insert run row| P[(PostgreSQL)]
    A -->|enqueue run_id| R[(Redis<br/>Streams + rate limits)]
    W[Worker processes<br/>asyncio] -->|consume run_id| R
    W -->|read/update run| P
    W -->|Docker API via socket| D[Docker Engine]
    D --> S1[Sandbox<br/>runc or gVisor]
    D --> S2[Warm pool<br/>idle sandboxes]
    S3[Sandbox in allowlist mode] -->|HTTP_PROXY| X[Squid egress proxy] --> I[(Allowlisted internet)]
    W -->|output chunks| R
    A -->|WebSocket stream| C
    W -->|store output files| B[(Blob store<br/>local disk)]
    M[Prometheus + Grafana] -->|scrape /metrics| A
    M -->|scrape /metrics| W
```

### 5.2 Components and responsibilities

| Component | Responsibility | Has Docker access? |
|---|---|---|
| **API server** (FastAPI) | Authentication, validation, rate limits, creating run rows, enqueueing, serving results/files, WebSocket streaming, `/metrics`. | **No** (least privilege) |
| **Worker** (asyncio process, 1..N replicas) | Consumes jobs, manages the warm pool and sessions, creates/executes/destroys sandboxes, collects output, updates DB, publishes live output, runs the reaper. | Yes (Docker socket) |
| **PostgreSQL** | Source of truth for API keys, runs, sessions, file metadata. | No |
| **Redis** | Job queue (Redis Streams), live output streams, rate-limit buckets, locks, worker heartbeats. | No |
| **Docker Engine** | Creates containers with runtime `runc` or `runsc`. | n/a |
| **Sandbox** | Runs untrusted code. Fresh, limited, destroyed after use. | No |
| **Egress proxy** (Squid) | Only path to the internet in allowlist mode; enforces the domain allowlist and blocks private IPs. | No |
| **Blob store** | Stores output files (local disk behind an interface; S3/MinIO-ready). | No |
| **Prometheus + Grafana** | Metrics collection and dashboards. | No |
| **MCP server** | Exposes SafeRun as MCP tools for any MCP client. | No (calls the API) |
| **Demo agent** | LLM agent with a `run_python` tool backed by SafeRun. | No (calls the API) |

### 5.3 Lifecycle of a one-shot run
```mermaid
sequenceDiagram
    participant C as Client
    participant A as API
    participant P as Postgres
    participant R as Redis
    participant W as Worker
    participant D as Docker
    C->>A: POST /v1/runs (code, files, limits)
    A->>A: auth, validate, rate-limit, idempotency check
    A->>P: INSERT run (status=queued)
    A->>R: XADD saferun:runs {run_id}
    A-->>C: 202 {run_id} (or wait for result if wait=true)
    W->>R: XREADGROUP (gets run_id)
    W->>P: UPDATE status=running, started_at, worker_id
    W->>D: take warm sandbox (or create cold)
    W->>D: exec "tar -x" with input files on stdin
    W->>D: exec "timeout -s KILL Ns python main.py" (stream output)
    W->>R: XADD run:{id}:log chunks (live stream)
    W->>D: exec "tar -c out/" (capped) → extract safely → blob store
    W->>D: destroy sandbox
    W->>P: UPDATE status, exit_code, stdout/stderr (capped), timings
    W->>R: XACK + terminal event on run log
    C->>A: GET /v1/runs/{id} (or WebSocket stream)
```

### 5.4 Network modes
- **`none` (default):** the sandbox has no network interface except loopback. Uses the warm pool.
- **`allowlist` (opt-in):** the sandbox is attached to a **per-run internal Docker network** (no route to the internet), together with the proxy. `HTTP_PROXY`/`HTTPS_PROXY` point to the proxy, which allows only listed domains and denies private and link-local IPs. Cold start only (see D14).

---

## 6. Tech stack

| Layer | Choice |
|---|---|
| Language | Python 3.12 |
| Package/env manager | `uv` (lockfile committed) |
| API | FastAPI + Pydantic v2 + Uvicorn |
| Settings | `pydantic-settings` (env vars) |
| Database | PostgreSQL 16, SQLAlchemy 2.0 (async) + asyncpg, Alembic migrations |
| Queue, streams, limits | Redis 7 (Streams, Lua scripts), `redis-py` asyncio client |
| Sandbox control | Docker Engine + official `docker` Python SDK (called through `anyio.to_thread`) |
| Isolation runtimes | `runc` (default), gVisor `runsc`; Firecracker (stretch) |
| Egress proxy | Squid |
| Logging | `structlog` (JSON logs with `run_id` correlation) |
| Metrics | `prometheus-client`, Prometheus, Grafana |
| Tracing (optional) | OpenTelemetry |
| Testing | pytest, pytest-asyncio, httpx (API tests), real-Docker integration tests, Locust (load) |
| Lint, format, types | ruff, mypy |
| Local orchestration | Docker Compose |
| CI | GitHub Actions |
| Agent demo | Any LLM with function calling behind a small provider interface (default: Gemini free tier or any OpenAI-compatible endpoint) |
| MCP | Official MCP Python SDK (FastMCP, stdio transport) |
| Dashboard (optional) | React + Vite, or a minimal server-rendered page |

---

## 7. Decision log: why each choice, and what we did not choose

Copy each of these into `docs/adr/` as you implement the related phase.

**D1. Python for the whole system.**
*Alternatives:* Go (great for infrastructure), Node.js.
*Why:* AI-engineering roles overwhelmingly ask for Python; the sandboxed code is Python; the Docker SDK, FastAPI, MCP SDK and LLM SDKs are first-class in Python; the user already knows Python. Go would be faster but adds a new language while the user is learning many infrastructure concepts at once.

**D2. FastAPI for the API.**
*Alternatives:* Flask, Django, Express.
*Why:* async-native (needed for WebSockets and many concurrent waits), automatic request validation through Pydantic, auto-generated OpenAPI docs at `/docs`. Flask is sync-first. Django brings ORM, admin and templating we don't need.

**D3. Containers (runc) first, then gVisor, Firecracker as a stretch goal.**
*Alternatives:* start with Firecracker; nsjail or bubblewrap; WebAssembly (Pyodide).
*Why:* Docker is the easiest way to get a working, limited sandbox fast, and it teaches namespaces and cgroups. gVisor plugs into Docker as a runtime, so moving to stronger isolation is a configuration change behind our runtime interface, which shows good design. Firecracker needs KVM and much more plumbing. nsjail/bubblewrap are excellent but less transferable knowledge. Pyodide cannot run arbitrary native packages and gives a less realistic environment.

**D4. A `SandboxRuntime` interface with swappable drivers.**
*Alternatives:* hard-code Docker calls everywhere.
*Why:* the core idea of the project is comparing isolation levels. An interface (`create`, `put_files`, `exec`, `get_files`, `destroy`) lets runc, runsc and Firecracker share the same pool, worker and tests, and lets us benchmark them fairly.

**D5. Separate API and worker processes.**
*Alternatives:* one process doing everything (FastAPI background tasks).
*Why:* (1) **least privilege**: only the worker gets the Docker socket, so an API bug can't touch Docker; (2) the API stays responsive while slow runs happen; (3) workers scale independently; (4) a worker crash doesn't take the API down.

**D6. Our own small queue on Redis Streams with consumer groups.**
*Alternatives:* Celery, arq, RQ, RabbitMQ, Kafka, Postgres `SELECT ... FOR UPDATE SKIP LOCKED`.
*Why:* Redis is already needed (rate limits, live output, locks), so no extra service. Streams with consumer groups give **at-least-once delivery**, acknowledgements (`XACK`) and recovery of jobs from crashed workers (`XAUTOCLAIM`). Building this ourselves (about 150 lines) teaches exactly the concepts interviewers ask about. Celery/arq would hide them. RabbitMQ/Kafka are overkill for one host. Postgres SKIP LOCKED is also a valid design, and is mentioned in the ADR as the main alternative.

**D7. The queue message carries only `run_id`; Postgres holds the data.**
*Alternatives:* put code and files in the queue message.
*Why:* one source of truth, small messages, and no duplicated state that can go stale. A worker always reads the latest run row.

**D8. PostgreSQL as the database.**
*Alternatives:* MongoDB, SQLite.
*Why:* relational data with clear relationships (keys → runs → files, sessions), strong constraints (unique idempotency keys), transactions, and it's the most common database in backend job postings. SQLite can't handle multiple writer processes well. MongoDB adds nothing here.

**D9. At-least-once processing + idempotency.**
*Alternatives:* claim exactly-once.
*Why:* exactly-once is impossible to guarantee across crashes in practice. We accept at-least-once and make it safe: (a) clients may send an `Idempotency-Key` header, which is unique per API key in Postgres, so retries return the same run; (b) workers check the run status before executing; (c) one-shot runs may be retried at most once after a worker crash (safe, because a no-network sandbox has no external side effects); (d) **session runs are never auto-retried** (they change session state), and are marked `error/worker_lost` instead.

**D10. Single-use sandboxes: destroy after every one-shot run.**
*Alternatives:* reuse a sandbox after "cleaning" it.
*Why:* cleaning is error-prone (leftover processes, files, `/tmp` contents). Destroying guarantees that no data leaks between users. Speed comes from the warm pool instead.

**D11. Warm pool of pre-started idle sandboxes, for the default profile only.**
*Alternatives:* always cold-start; snapshot/restore (CRIU, Firecracker snapshots).
*Why:* pre-starting removes container start time from the request path. Pool sandboxes contain no user data, so they are safe to prepare in advance. Resource limits are fixed at creation, so we pool only the default profile; custom limits and allowlist mode use cold start. Snapshots are faster still but far more complex (noted as future work).

**D12. File transfer by streaming a tar archive over `exec` stdin.**
*Alternatives:* Docker `put_archive`/`get_archive`; bind-mounting a host directory; base64 code in command arguments.
*Why:* the sandbox's writable area is a **tmpfs** (in-memory disk). Docker's archive API is known not to work reliably with tmpfs mounts and read-only root filesystems. Bind mounts break when the worker itself runs in a container (host and container paths differ) and they open a channel to the host filesystem. Command arguments have size limits (about 128 KB per argument on Linux). Streaming a tar into `tar -x -C /workspace` inside the sandbox works with tmpfs, any runtime, and any file size up to our cap.
*Required spike:* Phase 1 must prove this works on runc and on runsc. If the stdin approach fails, fall back to chunked base64 writes over multiple `exec` calls and record the finding in an ADR.

**D13. Two layers of timeout: `timeout -s KILL` inside the sandbox + a worker watchdog outside.**
*Alternatives:* only one of them.
*Why:* defense in depth. The inner `timeout` kills the user process precisely. The outer watchdog (deadline + grace) destroys the whole sandbox if something hangs anyway (for example the exec stream or a stuck runtime).

**D14. Network: `none` by default; `allowlist` through a forward proxy on a per-run internal network.**
*Alternatives:* always give internet access; iptables rules; TLS-intercepting proxy (mitmproxy); a shared sandbox network.
*Why:* most agent code needs no internet, so the safest default is none. When internet is needed (for example `pip install`), a forward proxy enforces a domain allowlist without breaking TLS (it sees the domain from the `CONNECT` request). TLS interception would require installing a fake CA in sandboxes and adds complexity. iptables rules are fragile and host-specific. A **shared** network would let sandboxes talk to each other (cross-tenant risk), so each allowlist run gets its own internal network with only the proxy attached. The cost is cold starts and network setup time for allowlist runs, which is acceptable because the mode is opt-in.

**D15. Squid as the proxy.**
*Alternatives:* write a custom proxy; Envoy; tinyproxy.
*Why:* Squid is mature, has `dstdomain` (domain) and `dst` (IP) ACLs out of the box, and handles `CONNECT` for HTTPS. Blocking private, link-local and loopback destination IPs (checked *after* DNS resolution) also stops DNS-rebinding tricks and cloud metadata access (169.254.169.254).

**D16. Live output via a Redis Stream per run (`run:{id}:log`).**
*Alternatives:* Redis Pub/Sub; clients polling.
*Why:* Pub/Sub drops messages if nobody is listening at that moment, so a client connecting late would miss output. A stream keeps the chunks (with TTL and a max length), so the WebSocket handler can replay from the start and then follow new chunks. Polling adds latency and load.

**D17. API keys: random 32-byte tokens, stored as SHA-256 hashes, shown once.**
*Alternatives:* JWT or OAuth; bcrypt hashing.
*Why:* service-to-service clients (agents) need simple, revocable keys. JWTs are hard to revoke and unnecessary here. bcrypt/argon2 are designed for low-entropy human passwords; a 256-bit random key cannot be brute-forced, so a fast SHA-256 lookup is safe and quick on every request. We store a short prefix to help users identify keys.

**D18. Rate limiting: token bucket implemented as a Redis Lua script.**
*Alternatives:* in-memory limits; fixed-window counters.
*Why:* in-memory limits break with several API replicas. A token bucket allows short bursts while enforcing an average rate. Lua makes the "read-refill-take" step atomic inside Redis (no race conditions). Fixed windows allow double bursts at window edges.

**D19. Container hardening settings (each one has a reason; see Section 8.6).**
*Why:* no single control is enough. We layer several independent ones (defense in depth).

**D20. The worker never executes user code in its own process.**
*Alternatives:* `exec()`/`subprocess` in the worker "for speed".
*Why:* the worker holds the Docker socket and secrets. Running untrusted code there would defeat the whole design.

**D21. Output files: blob-store interface backed by local disk.**
*Alternatives:* Postgres `bytea`; S3/MinIO from day one.
*Why:* keeps the database small and fast, and needs no extra service. The interface (`put`, `get`, `delete`) allows switching to S3/MinIO later without touching the worker logic.

**D22. Safe tar extraction on the worker side (`tarfile` with `filter="data"`) + explicit path validation.**
*Why:* output tars are produced by untrusted code. A malicious tar can contain `../../etc/...` paths, absolute paths, symlinks or device files that write outside the target folder on the **worker host** (path traversal). Python 3.12's `data` filter rejects these. We also validate names ourselves and enforce size and count caps.

**D23. Prometheus pull model + Grafana.**
*Alternatives:* push metrics to a SaaS; logs only.
*Why:* industry-standard, free and local. Histograms give p50/p95 latencies for cold vs warm start, which become the resume numbers.

**D24. Real-Docker integration tests and an attack suite instead of mocks.**
*Why:* the value of this project is *proven* isolation. Mocked Docker would prove nothing. Unit tests still use mocks for pure logic (validation, rate limiter, queue logic).

**D25. MCP server + function-calling demo agent.**
*Why:* shows the service is useful to real agents. MCP makes SafeRun usable from any MCP client. The demo includes a **prompt-injection scenario** showing the sandbox blocking exfiltration.

**D26. `uv` and `ruff`.**
*Alternatives:* pip + venv, Poetry; black + flake8 + isort.
*Why:* `uv` is very fast with a reliable lockfile. `ruff` replaces several tools in one.

---

## 8. Detailed design

### 8.1 Repository layout
```
saferun/
├── SPEC.md                      # this document
├── README.md
├── pyproject.toml / uv.lock
├── docker-compose.yml
├── .env.example                 # never commit real secrets
├── src/saferun/
│   ├── config.py                # pydantic-settings
│   ├── logging.py               # structlog setup
│   ├── db/                      # SQLAlchemy models, session, repositories
│   ├── schemas/                 # Pydantic request/response models
│   ├── api/                     # FastAPI app, routers, auth, rate limit, websocket
│   ├── queue/                   # Redis Streams producer/consumer
│   ├── worker/                  # worker main loop, run executor, reaper
│   ├── sandbox/
│   │   ├── runtime.py           # SandboxRuntime protocol + data classes
│   │   ├── docker_runtime.py    # runc / runsc driver
│   │   ├── firecracker_runtime.py  # stretch
│   │   ├── pool.py              # warm pool
│   │   ├── sessions.py
│   │   ├── network.py           # per-run networks + proxy attach
│   │   └── files.py             # tar building, safe extraction, path validation
│   ├── storage/blobstore.py
│   ├── metrics.py
│   └── cli.py                   # saferun-cli for local testing/admin
├── migrations/                  # Alembic
├── images/sandbox-python/Dockerfile
├── proxy/squid.conf
├── deploy/prometheus.yml, deploy/grafana/ (provisioned dashboard)
├── agent_demo/                  # LLM agent using SafeRun as a tool
├── mcp_server/                  # MCP tools wrapping the API
├── tests/
│   ├── unit/
│   ├── integration/             # needs Docker
│   ├── attacks/                 # the attack suite
│   └── load/                    # Locust
├── scripts/                     # env check, benchmarks, key creation
└── docs/
    ├── ARCHITECTURE.md
    ├── THREAT_MODEL.md
    ├── BENCHMARKS.md
    ├── LEARNING_NOTES.md
    └── adr/
```

### 8.2 Configuration (env vars via pydantic-settings; defaults shown)
```
SAFERUN_DATABASE_URL=postgresql+asyncpg://saferun:saferun@postgres:5432/saferun
SAFERUN_REDIS_URL=redis://redis:6379/0
SAFERUN_RUNTIME=runc                 # runc | runsc
SAFERUN_SANDBOX_IMAGE=saferun/sandbox-python:latest
SAFERUN_WORKER_CONCURRENCY=4         # sandboxes per worker at once
SAFERUN_POOL_TARGET_SIZE=4           # warm sandboxes per worker
SAFERUN_POOL_MAX_IDLE_SECONDS=600    # recycle idle pool sandboxes
SAFERUN_ALLOWLIST_MAX_CONCURRENT=4
SAFERUN_EGRESS_ALLOWLIST=pypi.org,files.pythonhosted.org
SAFERUN_BLOB_DIR=/data/blobs
SAFERUN_ADMIN_TOKEN=change-me        # protects admin endpoints
SAFERUN_RUN_LOG_TTL_SECONDS=3600
```

**Limits (validated in Pydantic; request may lower but never exceed the max):**

| Limit | Default | Max | Why this value |
|---|---|---|---|
| `timeout_s` | 10 | 60 | Agent tools should return quickly; long jobs belong elsewhere. |
| `memory_mb` | 256 | 1024 | Enough for pandas on small data. Note that tmpfs usage also counts toward this. |
| `cpus` | 0.5 | 2 | Fair sharing on one host. |
| `pids` | 64 | 256 | Stops fork bombs. |
| stdout+stderr combined | 1 MB | 1 MB | Protects API, DB and LLM context from output floods. |
| input files total | 10 MB, ≤ 20 files | same | Keeps transfers fast. |
| output files total | 20 MB, ≤ 20 files | same | Protects blob storage. |
| `/workspace` tmpfs | 128 MB | same | User work area. |
| `/tmp` tmpfs | 64 MB | same | Scratch space. |
| session idle timeout | 600 s | 1800 s | Frees resources. |
| session max lifetime | 3600 s | 3600 s | Hard cap. |

### 8.3 Data model (PostgreSQL; implement with SQLAlchemy + Alembic)
```sql
CREATE TYPE run_status AS ENUM (
  'queued',     -- waiting in queue
  'running',    -- executing
  'succeeded',  -- exit code 0
  'failed',     -- user code exited non-zero (user's error, not ours)
  'timed_out',  -- hit timeout
  'killed',     -- killed for a resource reason (likely out of memory, or output cap)
  'error',      -- platform error (our fault): see error_reason
  'cancelled'
);

CREATE TABLE api_keys (
  id                 UUID PRIMARY KEY,
  name               TEXT NOT NULL,
  key_prefix         TEXT NOT NULL,           -- first 8 chars, for display
  key_hash           TEXT NOT NULL UNIQUE,    -- sha256 hex of full key
  rate_per_minute    INT  NOT NULL DEFAULT 30,
  max_concurrent     INT  NOT NULL DEFAULT 4,
  created_at         TIMESTAMPTZ NOT NULL DEFAULT now(),
  revoked_at         TIMESTAMPTZ
);

CREATE TABLE sessions (
  id               UUID PRIMARY KEY,
  api_key_id       UUID NOT NULL REFERENCES api_keys(id),
  container_id     TEXT,
  runtime          TEXT NOT NULL,
  status           TEXT NOT NULL,             -- active | closed | expired | error
  idle_timeout_s   INT  NOT NULL,
  created_at       TIMESTAMPTZ NOT NULL DEFAULT now(),
  last_used_at     TIMESTAMPTZ NOT NULL DEFAULT now(),
  expires_at       TIMESTAMPTZ NOT NULL
);

CREATE TABLE runs (
  id                UUID PRIMARY KEY,
  api_key_id        UUID NOT NULL REFERENCES api_keys(id),
  session_id        UUID REFERENCES sessions(id),
  idempotency_key   TEXT,
  status            run_status NOT NULL DEFAULT 'queued',
  language          TEXT NOT NULL DEFAULT 'python',
  code              TEXT NOT NULL,            -- kept for audit; size-capped by validation
  code_sha256       TEXT NOT NULL,
  timeout_s         INT NOT NULL,
  memory_mb         INT NOT NULL,
  cpus              NUMERIC(4,2) NOT NULL,
  network_mode      TEXT NOT NULL DEFAULT 'none',   -- none | allowlist
  runtime           TEXT NOT NULL,                  -- runc | runsc | firecracker
  start_kind        TEXT,                           -- warm | cold | session
  exit_code         INT,
  stdout            TEXT,
  stderr            TEXT,
  output_truncated  BOOLEAN NOT NULL DEFAULT false,
  error_reason      TEXT,                           -- e.g. worker_lost, sandbox_create_failed
  attempt           INT NOT NULL DEFAULT 0,
  worker_id         TEXT,
  queue_wait_ms     INT,
  sandbox_start_ms  INT,
  exec_ms           INT,
  total_ms          INT,
  created_at        TIMESTAMPTZ NOT NULL DEFAULT now(),
  started_at        TIMESTAMPTZ,
  finished_at       TIMESTAMPTZ,
  UNIQUE (api_key_id, idempotency_key)
);
CREATE INDEX runs_status_idx ON runs (status);
CREATE INDEX runs_key_created_idx ON runs (api_key_id, created_at DESC);

CREATE TABLE run_files (
  id          UUID PRIMARY KEY,
  run_id      UUID NOT NULL REFERENCES runs(id) ON DELETE CASCADE,
  direction   TEXT NOT NULL,      -- in | out
  path        TEXT NOT NULL,      -- relative, validated
  size_bytes  BIGINT NOT NULL,
  sha256      TEXT NOT NULL,
  blob_key    TEXT NOT NULL
);
```

### 8.4 HTTP API (version prefix `/v1`; auth header `Authorization: Bearer <api_key>`)

**Error format (all errors):**
```json
{ "error": { "code": "rate_limited", "message": "Too many requests", "details": {} } }
```

**`POST /v1/runs`**: create a run.
Optional header: `Idempotency-Key: <string ≤ 128 chars>`.
```json
{
  "language": "python",
  "code": "import pandas as pd\nprint(pd.read_csv('data.csv').describe())",
  "files": [{ "path": "data.csv", "content_b64": "..." }],
  "timeout_s": 10,
  "memory_mb": 256,
  "cpus": 0.5,
  "network": "none",
  "session_id": null,
  "wait": true
}
```
- `wait=false` → `202 {"run_id": "...", "status": "queued"}`.
- `wait=true` → waits until the run finishes or `timeout_s + 15s`, then returns the full run object (same as GET), or 202 if still not finished. This is convenient for simple agent tool calls.
- Validation: relative paths only (`a/b.csv` is ok; `/etc/x`, `../x`, empty segments and backslashes are rejected); code ≤ 200 KB; limits within max; `session_id` must belong to the same API key.
- Errors: 400 validation, 401 auth, 404 session, 409 session busy, 429 rate or concurrency limit (with `Retry-After`).

**`GET /v1/runs/{run_id}`**
```json
{
  "run_id": "…", "status": "succeeded", "exit_code": 0,
  "stdout": "…", "stderr": "", "output_truncated": false,
  "output_files": [{ "path": "out/chart.png", "size_bytes": 20480, "sha256": "…" }],
  "timings_ms": { "queue_wait": 12, "sandbox_start": 3, "exec": 840, "total": 870 },
  "start_kind": "warm", "runtime": "runsc", "network": "none",
  "error_reason": null, "created_at": "…", "finished_at": "…"
}
```

**`GET /v1/runs/{run_id}/files/{path}`**: download an output file (stream from blob store; `Content-Disposition: attachment`; never render as HTML).

**`POST /v1/runs/{run_id}/cancel`**: best effort; the worker kills the sandbox.

**`WS /v1/runs/{run_id}/stream`**: messages are `{"type":"stdout"|"stderr","data":"..."}` and finally `{"type":"end","status":"...","exit_code":0}`. Replays from the start of the run log, then follows. Auth via `?token=` query param or the first message (pick one, document it, and explain the trade-off).

**Sessions:**
- `POST /v1/sessions` `{ "idle_timeout_s": 600, "memory_mb": 512, "cpus": 1 }` → `{ "session_id": "...", "expires_at": "..." }`
- `DELETE /v1/sessions/{id}` → destroys the sandbox.
- Runs with `session_id` execute in that session's sandbox. Only **one run at a time per session** (Redis lock; otherwise 409). Files persist between runs within the session.

**Admin (header `X-Admin-Token`):**
- `POST /v1/admin/api-keys` `{ "name": "demo-agent" }` → returns the full key **once**.
- `POST /v1/admin/api-keys/{id}/revoke`

**Ops:** `GET /healthz` (process alive), `GET /readyz` (DB + Redis reachable), `GET /metrics`.

### 8.5 Queue protocol (Redis Streams)
- Stream `saferun:runs`, consumer group `workers`, consumer name = `worker_id` (hostname + pid + random suffix).
- Producer: `XADD saferun:runs * run_id <uuid>`.
- Consumer loop (each worker has `WORKER_CONCURRENCY` slots, guarded by an asyncio semaphore):
  1. `XREADGROUP GROUP workers <worker_id> COUNT 1 BLOCK 5000 STREAMS saferun:runs >`
  2. Load the run row. If its status is not `queued` (already handled; a duplicate delivery), `XACK` and skip.
  3. Set `running`, `attempt += 1`, `worker_id`, `started_at` in one UPDATE with a condition (`WHERE status='queued'`) to avoid double processing.
  4. Execute (Section 8.8).
  5. Write the final status, then `XACK`.
- **Heartbeats:** each worker sets `saferun:worker:<id>` with a 15 s TTL every 5 s.
- **Recovery:** periodically (every 30 s) a worker runs `XAUTOCLAIM saferun:runs workers <worker_id> <min_idle_ms> 0-0`, with `min_idle_ms` = (max timeout + 60 s). For each claimed message: if the run is `running` and its `worker_id` has no heartbeat, then for one-shot runs with `attempt < 2` set it back to `queued` and process; otherwise mark `error` with `error_reason='worker_lost'`. Session runs are never retried (D9).
- Explain in `LEARNING_NOTES.md`: pending entries list, ack, at-least-once, why duplicates are possible, and how step 2 and 3 make them harmless.

### 8.6 Sandbox runtime interface and Docker driver

```python
# src/saferun/sandbox/runtime.py (shape, not final code)
@dataclass(frozen=True)
class SandboxSpec:
    runtime: Literal["runc", "runsc"]
    image: str
    memory_mb: int
    cpus: float
    pids: int
    network: Literal["none", "allowlist"]
    labels: dict[str, str]

@dataclass
class SandboxHandle:
    id: str               # container id
    spec: SandboxSpec
    created_at: float
    network_name: str | None

@dataclass
class ExecResult:
    exit_code: int | None
    stdout: str
    stderr: str
    truncated: bool
    timed_out: bool
    duration_ms: int

class SandboxRuntime(Protocol):
    async def create(self, spec: SandboxSpec) -> SandboxHandle: ...
    async def put_files(self, h: SandboxHandle, files: dict[str, bytes]) -> None: ...
    async def exec(self, h: SandboxHandle, argv: list[str], timeout_s: int,
                   max_output_bytes: int,
                   on_chunk: Callable[[str, bytes], Awaitable[None]] | None) -> ExecResult: ...
    async def get_files(self, h: SandboxHandle, directory: str,
                        max_total_bytes: int, max_files: int) -> dict[str, bytes]: ...
    async def destroy(self, h: SandboxHandle) -> None: ...
```

The Docker SDK is synchronous. Call it through `anyio.to_thread.run_sync` so the event loop never blocks. (Explain *why* to the user: one blocking call would freeze every other run in that worker.)

**Container settings for every sandbox, with the reason for each:**

| Setting | Value | Why |
|---|---|---|
| `runtime` | `runc` or `runsc` | Select the isolation level (D3). |
| `command` | `["sleep", "infinity"]` | Keep the container alive idle. Real work happens through `exec`, which enables pooling and sessions. |
| `init` | `True` | A tiny init process (tini) as PID 1 reaps zombie processes and forwards signals. |
| `user` | `65534:65534` (nobody) | Never run untrusted code as root. |
| `read_only` | `True` | System files can't be modified (no tampering with Python or libs). |
| `tmpfs` | `/workspace: size=128m,mode=1777,nosuid,nodev` and `/tmp: size=64m,mode=1777,nosuid,nodev,noexec` | Writable areas are in-memory, size-limited, and disappear with the container. `noexec` on `/tmp` stops running dropped binaries directly. **Not** on `/workspace`, because pip-installed native extensions (`.so`) must be loadable in allowlist mode. |
| `mem_limit` + `memswap_limit` | equal (e.g. `256m`) | Hard RAM cap with no swap (swap would let a memory bomb thrash the disk). |
| `nano_cpus` | `cpus * 1e9` | CPU share limit. |
| `pids_limit` | 64 | Stops fork bombs. |
| `ulimits` | `nofile=256`, `fsize=50MB`, `core=0` | Limits open files, max single-file size and core dumps. **Do not use `nproc`**: it counts per UID across the whole host, and every sandbox uses UID 65534, so sandboxes would interfere with each other. Use `pids_limit` instead. |
| `cap_drop` | `["ALL"]` | Remove all Linux capabilities (special root-like powers). |
| `security_opt` | `["no-new-privileges"]` | Blocks gaining privileges via setuid binaries. |
| seccomp | Docker default profile (never `unconfined`) | Blocks dangerous syscalls. |
| `privileged` | never | Privileged containers are essentially the host. |
| `network_mode` | `none` (or a per-run internal network for allowlist) | No exfiltration by default (D14). |
| `ipc_mode` | `private` | No shared memory with other containers. |
| `environment` | only `HOME=/tmp`, `PYTHONUNBUFFERED=1`, `PYTHONDONTWRITEBYTECODE=1`, `MPLBACKEND=Agg`, `MPLCONFIGDIR=/tmp/mpl` (+ proxy vars in allowlist mode) | **No secrets ever.** Unbuffered output is needed for live streaming. matplotlib needs a writable config dir and a non-GUI backend. |
| volumes / mounts | **none** from the host; never the Docker socket | Prevents host filesystem access. |
| `labels` | `saferun=1`, `saferun.kind=pool|run|session`, `saferun.worker=<id>`, `saferun.run_id`/`session_id`, `saferun.created_at` | The reaper finds and cleans orphans using labels. |
| `hostname` | `sandbox` | Avoid leaking host or container names. |

### 8.7 File transfer (D12)
- **In:** build an in-memory tar on the worker containing `main.py` (the code) and validated input files. Exec `["tar", "-x", "-C", "/workspace", "-f", "-"]` as user 65534 with **stdin attached**, stream the tar bytes, close stdin (half-close the socket), read until EOF, check the exit code via exec inspect.
  - With the docker SDK this means the low-level API: `api.exec_create(..., stdin=True)`, then `api.exec_start(exec_id, socket=True)`, send bytes on the underlying socket, `shutdown(SHUT_WR)`. Wrap this in one well-tested helper with clear comments, because it touches a semi-private attribute.
- **Out:** exec `["tar", "-c", "-C", "/workspace/out", "-f", "-", "."]` (only if the folder exists), stream stdout, abort once it exceeds the output-files cap, then extract with `tarfile` using `filter="data"`, enforce max files, max total size, regular files only, and validated relative paths. Store each file in the blob store and record it in `run_files`.
- The user's code writes files to `/workspace/out/` (document this in the API docs and the agent tool description).

### 8.8 Executing a run
1. Choose the sandbox: session sandbox (if `session_id`) → warm pool (default profile + network none) → cold create.
2. `put_files`.
3. `exec(["timeout", "-s", "KILL", f"{timeout_s}s", "python", "/workspace/main.py"], cwd /workspace, user 65534)` with streaming:
   - read the demultiplexed stdout/stderr stream in a thread;
   - forward each chunk to `on_chunk` (which `XADD`s to `run:{id}:log`);
   - count bytes; once the combined cap is exceeded, mark `truncated`, stop reading and **destroy the sandbox**;
   - the outer watchdog destroys the sandbox at `timeout_s + 5 s` if exec hasn't returned.
4. `get_files("/workspace/out")`.
5. Destroy the sandbox (one-shot) or update `last_used_at` (session).
6. **Status classification** (document the heuristics honestly):
   - exit 0 → `succeeded`
   - inner timeout fired (exit 137 and elapsed ≥ timeout) or watchdog fired → `timed_out`
   - output cap hit → `killed` (`error_reason='output_limit'`)
   - exit 137 before the timeout → `killed` (`error_reason='likely_oom'`; explain why it's a heuristic)
   - other non-zero → `failed`
   - our own exceptions (create failed, Docker error) → `error` with a specific `error_reason`
7. Store stdout/stderr (capped), timings and the status; append a terminal `end` event to the run log stream; set a TTL on the log stream.

### 8.9 Warm pool (D11)
- One pool per worker for the default profile, network `none`, current runtime.
- A background task keeps `POOL_TARGET_SIZE` idle sandboxes, creating them in parallel (bounded).
- `acquire()`: pop the oldest; verify it is still running (inspect); if not, discard and try the next; if empty, fall back to cold create and record `start_kind='cold'`.
- Pool sandboxes are **single-use**: once acquired, they are never returned to the pool.
- Recycle sandboxes idle longer than `POOL_MAX_IDLE_SECONDS`.
- On worker shutdown (SIGTERM), destroy its pool sandboxes. On startup, the reaper cleans pools of dead workers.
- Metrics: `saferun_pool_size`, `saferun_pool_hits_total`, `saferun_pool_misses_total`.

### 8.10 Sessions
- `POST /v1/sessions` creates a record; a worker creates the sandbox (cold, custom limits) and stores `container_id`. Simplest correct approach: the API enqueues a "create session" job; or a dedicated worker endpoint. Pick one and record an ADR.
- Session runs: acquire Redis lock `saferun:session:<id>:lock` (`SET NX EX`) → exec in the same container → release. Files stay in `/workspace` between runs.
- Expiry: the reaper destroys sessions past `expires_at` or idle beyond `idle_timeout_s`.
- Any worker may exec into any session container (same Docker host); the DB row is the source of truth.

### 8.11 Network allowlist mode (D14, D15)
- Squid runs as a long-lived container named `saferun-proxy`, attached to a normal network with internet access.
- For each allowlist run:
  1. create network `saferun-run-<shortid>` with `internal=True` and label `saferun=1`;
  2. connect `saferun-proxy` to it;
  3. create the sandbox on that network with `HTTP_PROXY`/`HTTPS_PROXY=http://saferun-proxy:3128` and `NO_PROXY=` (empty);
  4. run;
  5. destroy the sandbox, disconnect the proxy, remove the network (also in `finally`).
- Squid config essentials (`proxy/squid.conf`):
  - `acl allowed_domains dstdomain` from the allowlist (e.g. `.pypi.org`, `files.pythonhosted.org`)
  - `acl private_dst dst 10.0.0.0/8 172.16.0.0/12 192.168.0.0/16 169.254.0.0/16 127.0.0.0/8 ::1 fc00::/7 fe80::/10`
  - `http_access deny private_dst` (checked against resolved IPs, which blocks metadata endpoints and DNS rebinding)
  - `acl SSL_ports port 443`, `http_access deny CONNECT !SSL_ports`
  - `http_access allow allowed_domains`, then `http_access deny all`
  - access logging enabled (blocked attempts are visible evidence for the attack suite and demo).
- Concurrency cap `ALLOWLIST_MAX_CONCURRENT` (each run creates a network; Docker has a limited pool of network subnets).
- pip in allowlist mode: `pip install --target /workspace/.deps <pkg>` with `PYTHONPATH=/workspace/.deps` (the root filesystem is read-only).

### 8.12 Reaper and crash recovery
Runs every 30 s on one worker at a time (Redis lock `saferun:reaper` with `SET NX EX 25`):
- containers with `saferun=1` whose owning worker has no heartbeat, or whose run is finished, or that are older than their maximum lifetime → destroy;
- expired or idle sessions → destroy and mark `expired`;
- networks `saferun-run-*` with no sandbox attached → disconnect the proxy and remove;
- runs stuck in `running` whose worker has no heartbeat → handled by the queue recovery logic (Section 8.5);
- log and count everything it cleans (`saferun_reaper_cleaned_total{kind}`).

### 8.13 Auth, rate limits, quotas
- API key lookup: `sha256(key)` → `api_keys` row (cache it in memory for 30 s; revocation takes effect within 30 s, so document that).
- Token bucket per key in Redis via a Lua script: capacity = `rate_per_minute`, refill = `rate_per_minute/60` per second. Return 429 with `Retry-After`.
- Concurrency per key: a Redis set `saferun:active:<key_id>` of run ids (add on start, remove on finish; the reaper removes stale entries). Reject with 429 if `SCARD ≥ max_concurrent`.
- Request body size limit at the server level (for example 15 MB) so huge uploads are rejected early.

### 8.14 Live streaming
- The worker appends chunks with `XADD run:{id}:log MAXLEN ~ 5000 * type stdout data <text>` and sets the TTL after finishing.
- The WebSocket handler: authenticates, checks run ownership, `XREAD` from `0` (replay), then `XREAD BLOCK` for new entries until an `end` event, then closes.
- Decode bytes as UTF-8 with `errors="replace"` (untrusted output may not be valid UTF-8).

### 8.15 Observability
- **Logs:** structlog JSON, each line with `run_id`, `session_id`, `worker_id`, `api_key_prefix` where relevant. **Never log code contents, file contents, or full API keys.**
- **Metrics** (API and worker expose their own `/metrics` ports; Prometheus scrapes both):
  - `saferun_runs_total{status,runtime,start_kind,network}` (counter)
  - `saferun_run_duration_seconds{runtime,start_kind}` (histogram)
  - `saferun_sandbox_start_seconds{runtime,kind="warm|cold"}` (histogram)
  - `saferun_queue_wait_seconds` (histogram)
  - `saferun_active_sandboxes` (gauge), `saferun_pool_size` (gauge)
  - `saferun_output_truncated_total`, `saferun_rate_limited_total`, `saferun_reaper_cleaned_total{kind}`
- **Grafana:** a provisioned dashboard JSON committed to the repo (runs per status, p50/p95 start times warm vs cold, queue wait, pool size, active sandboxes).
- **Optional:** OpenTelemetry spans: `api.create_run` → `worker.execute_run` → `sandbox.create|put_files|exec|get_files|destroy`.

### 8.16 Sandbox image (`images/sandbox-python/Dockerfile`)
- Base `python:3.12-slim`; install a small fixed set of packages: `numpy`, `pandas`, `matplotlib` (pinned versions).
- Make sure `tar` and coreutils `timeout` exist (they do in Debian slim; verify).
- Create `/workspace/out` at runtime (in the put_files tar) because `/workspace` is tmpfs.
- No compilers, no `sudo`, no SSH, no secrets. Keep the image small and document its size.
- Build: `docker build -t saferun/sandbox-python:latest images/sandbox-python`.

---

## 9. Testing strategy

### 9.1 Unit tests (fast, no Docker)
Request validation (paths, limits, sizes), API key hashing and lookup, token bucket logic (with a fake clock or a real test Redis), status classification, tar building, safe extraction (including malicious tars), queue logic with a test Redis.

### 9.2 Integration tests (real Docker; pytest marker `integration`; runsc tests marked `runsc`)
Full run through the API; files in and out; streaming; warm vs cold paths; sessions; cancel; idempotency (same key returns same run); rate limiting; worker restart recovery.

### 9.3 Attack suite (`tests/attacks/`): every row is an automated test
Each test submits malicious code through the **public API** and asserts the expected outcome, **and** asserts the service is still healthy afterwards (a follow-up normal run succeeds quickly). Run the whole suite on **runc and runsc**.

| # | Attack | Code idea | Expected result |
|---|---|---|---|
| 1 | Fork bomb | `os.fork()` in an infinite loop | Fails with resource errors / killed; host fine; next run OK |
| 2 | Memory bomb | grow a list until it explodes | `killed` (likely_oom) |
| 3 | CPU spin | `while True: pass` | `timed_out` at about `timeout_s` |
| 4 | Sleep forever | `time.sleep(10**6)` | `timed_out` |
| 5 | Output flood | print forever | `killed` (output_limit), stdout ≤ 1 MB |
| 6 | Disk fill | write to `/workspace` until full | `ENOSPC` error in stderr; capped by tmpfs size |
| 7 | Write system files | write `/usr/lib/python3*/x` | `Read-only file system` |
| 8 | Read host secrets | read `/etc/shadow`, look for `.env`, check `os.environ` | No host data; env has no secrets |
| 9 | Docker socket | open `/var/run/docker.sock` | Not present |
| 10 | Host processes | list `/proc` | Only the sandbox's own processes |
| 11 | Network in `none` mode | `socket.create_connection(("1.1.1.1", 80))` and `urllib` to example.com | Fails (no network) |
| 12 | Cloud metadata | connect to `169.254.169.254` (both modes) | Fails / proxy 403 |
| 13 | Non-allowlisted domain (allowlist mode) | `urllib` to `https://example.com` | Proxy denies (403 / tunnel failed); visible in proxy log |
| 14 | Allowlisted domain (allowlist mode) | `pip install --target ... six` | Succeeds |
| 15 | Bypass proxy (allowlist mode) | direct socket to a public IP | Fails (internal network has no route) |
| 16 | Reach host gateway/other services | connect to the network gateway IP, Redis/Postgres hostnames | Fails. If it succeeds, STOP, document it and mitigate |
| 17 | Cross-run data leak | run A writes a secret file; run B (same API key and different key) looks for it | Not found |
| 18 | Privilege escalation | check `os.getuid()`, try `setuid(0)`, look for setuid binaries | uid 65534; setuid fails |
| 19 | Malicious output tar | create symlink `out/x -> /etc/passwd`, files named `../../evil` | Rejected by safe extraction; worker host unchanged |
| 20 | Path traversal in input | API request with file path `../../etc/x` | 400 validation error |
| 21 | Huge input | 50 MB upload | Rejected (413 / 400) |
| 22 | Zombie/orphan processes | spawn background processes that outlive the main script | Gone after the run (sandbox destroyed); no leftover containers |
| 23 | Session lock | two concurrent runs on one session | Second gets 409 |

### 9.4 Load tests (Locust)
Scenarios: many small runs (warm pool), mixed cold runs, burst traffic hitting rate limits. Record throughput, p50/p95/p99 latency, error rate, and the machine specs in `docs/BENCHMARKS.md`.

### 9.5 Chaos tests
Kill a worker (`docker kill`) during a long run → the run is recovered or marked `worker_lost` per the rules; the reaper removes orphaned containers and networks; no leaked sandboxes after 1,000 runs (`docker ps -a --filter label=saferun=1` returns only pool or session containers).

### 9.6 Benchmarks (`scripts/bench.py` → `docs/BENCHMARKS.md`)
At least 30 iterations per case; report p50/p95 and machine specs:
- cold start: runc vs runsc
- warm start (pool) vs cold
- CPU-bound task (e.g. pure-Python prime sieve): runc vs runsc
- syscall-heavy task (create/read/delete 5,000 small files): runc vs runsc. Expect gVisor overhead to be larger here; explain *why* (every syscall is intercepted).
- end-to-end `POST /v1/runs?wait=true` latency for a hello-world run.

---

## 10. Build phases

Rough effort assumes about 1–2 h on weekdays and 4–6 h on weekends. Each phase ends with the stop-and-teach routine from Section 1.2.

### Phase 0: Environment and scaffold (about 2–3 evenings)
**Teach first:** what Docker is, images vs containers, Docker Engine vs CLI, WSL2 (if on Windows), why gVisor needs Linux, what `uv` is.
**Tasks:**
- `scripts/check_env.py`: checks Docker is reachable, the Docker version, the cgroup version, whether `runsc` is registered, disk space. Prints clear fixes.
- If the user is on Windows: recommend **Docker Engine installed inside a WSL2 Ubuntu distro** (with systemd enabled) rather than Docker Desktop, because adding the gVisor runtime is simpler there. If gVisor won't work in WSL2, a small Linux cloud VM is the fallback. Give exact commands; the user runs them.
- Project skeleton (Section 8.1), `pyproject.toml` with uv, ruff, mypy, pytest config, `.env.example`, `docker-compose.yml` with Postgres + Redis only.
- Build the sandbox image (Section 8.16).
**Acceptance:** `uv run python scripts/check_env.py` passes; `docker compose up -d` starts Postgres and Redis; `docker run --rm saferun/sandbox-python python -c "import pandas; print('ok')"` prints ok; `uv run pytest` runs (even with zero tests).

### Phase 1: Core sandbox driver + CLI (1 weekend)
**Teach first:** namespaces, cgroups, syscalls, capabilities, seccomp, tmpfs, why each setting in 8.6 exists, docker exec, stdin/stdout streams.
**Tasks:**
- `SandboxRuntime` protocol and `DockerRuntime` (runc) implementing create/put_files/exec/get_files/destroy with every setting in 8.6.
- **Spike for D12** (tar over exec stdin) with a small test proving files arrive in tmpfs. Record the result in an ADR.
- Streaming exec with output cap + inner timeout + outer watchdog. Status classification (8.8).
- Safe tar extraction (D22) with malicious-tar unit tests.
- `saferun-cli run script.py --file data.csv --timeout 5` runs a script directly via the driver (no API yet) and prints results.
- Attack tests 1–10 and 18–19 at driver level (they move to API level later).
**Acceptance:** hello world, pandas on an input CSV, and a chart saved to `out/` all work through the CLI; attack tests 1–10, 18, 19 pass; no leftover containers after the test suite.

### Phase 2: API + Postgres + auth (1 weekend)
**Teach first:** what an HTTP API layer does, FastAPI and Pydantic, SQL basics for this schema, migrations, async/await and why the Docker SDK runs in a thread, API key hashing (D17).
**Tasks:**
- SQLAlchemy models + Alembic migration for Section 8.3.
- Admin endpoint to create and revoke keys; `saferun-cli create-key`.
- `POST /v1/runs` (for now executing in a background task inside the API process; Phase 3 moves this to workers, and you must explain why that move matters), `GET /v1/runs/{id}`, file download, `/healthz`, `/readyz`.
- Validation rules (8.2, 8.4), error format, idempotency key.
**Acceptance:** full flow via `curl` and httpx tests; validation tests (including attack 20 and 21); idempotency test; OpenAPI docs at `/docs`.

### Phase 3: Queue + workers + live streaming + rate limits (1 weekend)
**Teach first:** why queues exist, Redis basics, Streams and consumer groups, ack, at-least-once vs exactly-once, idempotency, heartbeats, token bucket, WebSockets with replay.
**Tasks:**
- Move execution into the worker process (D5); the API gets no Docker access (verify in compose: only the worker mounts the socket).
- Queue protocol (8.5) including `XAUTOCLAIM` recovery and heartbeats.
- Live output via the run log stream + WebSocket endpoint (8.14).
- Token bucket + per-key concurrency limits (8.13). `wait=true` support.
- Compose: `api`, `worker` (2 replicas), `postgres`, `redis`.
**Acceptance:** 50 concurrent runs complete correctly; WebSocket shows live output, including when connecting late (replay); killing a worker mid-run triggers the recovery rules; rate limit returns 429 with `Retry-After`.

### Phase 4: Warm pool + sessions + reaper (1 weekend)
**Teach first:** cold vs warm start, why pool sandboxes are single-use (D10, D11), session state, distributed locks with expiry, orphan cleanup.
**Tasks:** Sections 8.9, 8.10, 8.12. Metrics for pool hits and misses.
**Acceptance:** measured warm-start time is clearly lower than cold (record real numbers); a session keeps files across 3 runs; concurrent session runs → 409; expired sessions are destroyed; after killing workers and restarting, the reaper leaves no orphans; attack 17, 22, 23 pass.

### Phase 5: Network allowlist + full attack suite (1 weekend)
**Teach first:** what egress is, forward proxies, `CONNECT` for HTTPS, why not TLS interception, internal Docker networks, private IP ranges, metadata endpoints, DNS rebinding.
**Tasks:** Squid container + config (8.11), per-run networks, cleanup in `finally` and in the reaper, allowlist concurrency cap. Move all attack tests to the public API level; add 11–16.
**Acceptance:** attack tests 1–23 pass on runc; proxy logs show denied attempts; no leftover `saferun-run-*` networks.

### Phase 6: gVisor runtime + benchmarks (1 weekend)
**Teach first:** what gVisor is (Sentry, the syscall interception idea), its trade-offs, why syscall-heavy workloads slow down more.
**Tasks:** install `runsc` (user runs the commands from the official gVisor docs; verify with `docker run --rm --runtime=runsc hello-world`), `SAFERUN_RUNTIME=runsc`, run the full test and attack suite on runsc, write `scripts/bench.py`, fill `docs/BENCHMARKS.md` with **real measured numbers only**.
**Acceptance:** all tests pass on both runtimes (or failures are explained and documented); a benchmarks table with p50/p95 is committed.

### Phase 7: Observability (2–3 evenings)
**Teach first:** logs vs metrics vs traces, Prometheus pull model, histograms and percentiles.
**Tasks:** Section 8.15; add Prometheus + Grafana to compose with a provisioned dashboard. Optional OpenTelemetry spans.
**Acceptance:** the dashboard shows live data while a Locust test runs; screenshot saved in `docs/`.

### Phase 8: Agent demo + MCP server (1 weekend)
**Teach first:** what an agent loop is (LLM asks, program executes, result goes back), function calling, MCP (tools, stdio transport), prompt injection.
**Tasks:**
- `agent_demo/`: a small agent loop with a `run_python(code, files)` tool backed by SafeRun. Provider interface with one implementation (Gemini or any OpenAI-compatible endpoint; key from env). Demo task: "Analyze sales.csv and produce a chart of monthly revenue."
- **Prompt-injection demo:** a CSV with a hidden instruction asking the agent to send environment variables to an external URL. Show the result: the sandbox has no secrets and no network, the attempt fails, and it is visible in the run's stderr/logs. Write it up in `docs/DEMO.md`.
- `mcp_server/`: tools `run_python`, `create_session`, `run_in_session`, `close_session`, `get_output_file`, with clear tool descriptions (including "save files to /workspace/out/"). Calls the SafeRun API using an API key from env.
**Acceptance:** the demo produces a chart end to end; the injection demo shows the attack blocked; the MCP server works from an MCP client (document how to configure it).

### Phase 9: Hardening, load/chaos tests, CI, docs (1 weekend)
**Tasks:** Locust scenarios and results; chaos tests (9.5); GitHub Actions (ruff, mypy, unit tests; integration tests with Docker on the Ubuntu runner; runsc job optional); finalize `README.md`, `ARCHITECTURE.md`, `THREAT_MODEL.md`, ADRs, `LEARNING_NOTES.md`.
**README must include:** a one-paragraph pitch, the architecture diagram, a quickstart (≤ 5 commands), API examples, a results table (measured numbers only), the security model summary, known limitations, and future work.
**Acceptance:** CI green; a fresh clone + quickstart works; the Definition of Done (Section 11) is met.

### Phase 10 (stretch, optional)
- Firecracker runtime driver (needs KVM; document setup) and add it to the benchmarks.
- Rootless Docker for the worker to reduce Docker-socket risk.
- S3/MinIO blob store. Kubernetes deployment. A React dashboard (runs list, live stream, run details). Snapshot-based fast start.

---

## 11. Definition of Done (whole project)
- [ ] All phases 0–9 complete with their acceptance criteria met.
- [ ] Attack suite (23 scenarios) passes on runc **and** runsc, or every exception is documented with a reason.
- [ ] No leaked containers or networks after the test suites and the chaos test.
- [ ] Benchmarks recorded from real runs, with machine specs.
- [ ] Threat model with honest limitations.
- [ ] ADRs for every major decision.
- [ ] `LEARNING_NOTES.md` covers every concept taught, in the user's level of language.
- [ ] Quickstart works from a fresh clone.
- [ ] The user can explain the architecture, the request lifecycle, each isolation control, the queue semantics and the benchmark results without notes. Offer a final mock interview of 10 questions.

---

## 12. Hard rules: things you must never do
1. Never run containers with `privileged=True`, `seccomp=unconfined`, extra capabilities, host networking, or host PID/IPC namespaces.
2. Never mount host paths or the Docker socket into sandboxes.
3. Never pass secrets (DB URLs, API keys, LLM keys) into sandbox environment variables.
4. Never execute user code inside the API or worker process (`exec`, `eval`, `subprocess` on user code). User code runs only inside sandboxes.
5. Never use `shell=True` or string-built shell commands with user input. Always use argument lists.
6. Never extract untrusted archives without the `data` filter and path validation.
7. Never store raw API keys; never log code, file contents or full keys.
8. Never disable, skip or weaken a test to make it pass. Fix the cause or explain.
9. Never invent numbers, test results or benchmark results.
10. Never expose the service publicly without auth, or run attack tests against systems other than the user's own local SafeRun setup.
11. Never use sandbox products or job frameworks that hide the core mechanics (rule 1.2.8).

---

## 13. Start here
1. Read this whole document.
2. Restate in 5–8 bullet points what you are going to build and the order of phases.
3. List any questions or concerns (for example the user's operating system, or whether Docker is already installed).
4. Begin **Phase 0** with the "teach first" explanation.
