# Architecture Decision Records

An ADR is a short note that records one design decision: the situation, the
options, what we chose and what it costs us. They are numbered so that ADR 0001 to
0026 match decisions D1 to D26 in `SPEC.md` section 7. ADRs 0027 and up are
decisions made while building.

| # | Decision | Phase |
|---|---|---|
| [0001](0001-python.md) | Python for the whole system | 0 |
| [0002](0002-fastapi.md) | FastAPI for the HTTP API | 2 |
| [0003](0003-runtimes-runc-then-gvisor.md) | Containers first, then gVisor, Firecracker as stretch | 1 |
| [0004](0004-sandbox-runtime-interface.md) | `SandboxRuntime` interface with swappable drivers | 1 |
| [0005](0005-separate-api-and-worker.md) | Separate API and worker processes | 3 |
| [0006](0006-redis-streams-queue.md) | Own small queue on Redis Streams | 3 |
| [0007](0007-queue-carries-run-id.md) | Queue message carries only `run_id` | 3 |
| [0008](0008-postgresql.md) | PostgreSQL as the database | 2 |
| [0009](0009-at-least-once-idempotency.md) | At-least-once processing + idempotency | 3 |
| [0010](0010-single-use-sandboxes.md) | Single-use sandboxes | 1 |
| [0011](0011-warm-pool.md) | Warm pool for the default profile | 4 |
| [0012](0012-file-transfer-tar-over-exec.md) | File transfer: tar over exec stdin (+ spike result) | 1 |
| [0013](0013-two-layer-timeouts.md) | Two layers of timeout | 1 |
| [0014](0014-network-none-and-allowlist.md) | Network `none` by default, `allowlist` via proxy | 5 |
| [0015](0015-squid-proxy.md) | Squid as the egress proxy | 5 |
| [0016](0016-live-output-redis-stream.md) | Live output through a Redis Stream per run | 3 |
| [0017](0017-api-keys-sha256.md) | API keys: random tokens stored as SHA-256 | 2 |
| [0018](0018-token-bucket-lua.md) | Rate limiting: token bucket in Lua | 3 |
| [0019](0019-container-hardening.md) | Layered container hardening | 1 |
| [0020](0020-worker-never-runs-user-code.md) | The worker never executes user code | 1 |
| [0021](0021-blob-store.md) | Output files in a blob-store interface | 2 |
| [0022](0022-safe-tar-extraction.md) | Safe tar extraction | 1 |
| [0023](0023-prometheus-grafana.md) | Prometheus + Grafana | 7 |
| [0024](0024-real-docker-tests.md) | Real-Docker integration and attack tests | 1 |
| [0025](0025-mcp-and-demo-agent.md) | MCP server + function-calling demo agent | 8 |
| [0026](0026-uv-and-ruff.md) | `uv` and `ruff` | 0 |
| [0027](0027-worker-runs-in-linux-container.md) | Worker and tests run in Linux containers (Windows host) | 0 |
| [0028](0028-oom-detection-from-cgroup.md) | OOM detection from cgroup `memory.events` | 1 |
| [0029](0029-session-lifecycle-via-queue.md) | Sessions are created by a queued job | 4 |
| [0030](0030-websocket-auth.md) | WebSocket auth: header or first message, never the URL | 3 |
| [0031](0031-schema-additions.md) | Small additions to the SPEC data model | 2 |
| [0032](0032-proxy-on-its-own-network.md) | Egress proxy on its own network | 5 |
| [0033](0033-gvisor-not-on-docker-desktop.md) | gVisor cannot be verified on Docker Desktop | 6 |
| [0034](0034-concurrency-and-session-locks.md) | Per-key concurrency and session locks taken by the API | 3 |
| [0035](0035-run-networks-without-host-address.md) | Per-run networks give the host no address | 5 |
| [0036](0036-background-sandbox-teardown.md) | Sandbox teardown runs in the background | 6 |
| [0037](0037-gvisor-runtime-differences.md) | Handle the ways gVisor behaves differently from runc | 9 |
