# SafeRun threat model

SafeRun runs code nobody has reviewed: code written by an LLM that may have been
prompt-injected, or by a hostile user. This page says what we protect, from whom,
how, how we know the controls work, and **what we do not protect against**.

## 1. Assets

1. **The host**: its files, processes, kernel and Docker daemon.
2. **Secrets held by SafeRun itself**: the database password, the admin token, API
   keys, LLM keys of the demo agent.
3. **Other tenants' data**: one API key's code, files and output must be invisible
   to every other key, and to later runs of the same key.
4. **Availability**: one bad run must not slow down or break the service for others.

## 2. Attackers

- **A1: untrusted code** inside a sandbox. Assumed to be fully hostile and to know
  this repository.
- **A2: a hostile API client** with a valid key: floods requests, sends huge or
  malformed inputs, tries path tricks, tries to read other tenants' runs.

Out of scope: an attacker who already controls the host, the Docker daemon, Redis or
Postgres, or who holds the admin token.

## 3. Trust boundaries

```
[ API client ] --(HTTP + API key)--> [ API server ]   trusted, no Docker access
                                          |
                                 [ Redis ] [ Postgres ]   trusted, internal network
                                          |
                                     [ Worker ]   trusted; holds the Docker socket
                                          |
                        ========= TRUST BOUNDARY =========
                                          |
                                     [ Sandbox ]   UNTRUSTED code
                                          |
                              (allowlist mode only)
                                  [ Squid proxy ] --> allowlisted domains
```

Everything the sandbox produces (stdout, stderr, exit code, output files, the output
tar) crosses the boundary back and is treated as hostile input by the worker and
the API.

## 4. Controls, and the test that proves each one

Every row of SPEC 9.3 is an automated test in `tests/attacks/` that performs the
attack for real against the local stack and checks the outcome.

### 4.1 Sandbox isolation (`sandbox/docker_runtime.py`, ADR 0019)

| Control | Setting | Attack test |
|---|---|---|
| Not root | `user=65534:65534` (nobody) | 7, 18 |
| No privileges can be gained | `cap_drop=[ALL]`, `no-new-privileges`, Docker's default seccomp profile | 18 |
| Read-only system files | `read_only=True`; writable only `/workspace` (tmpfs 128 MB, `nosuid,nodev`) and `/tmp` (64 MB, `noexec`) | 7 |
| Memory | `mem_limit` = `memswap_limit` (no swap); OOM detected from cgroup `memory.events` on runc (ADR 0028) and from Docker's `OOMKilled` under gVisor, where an OOM stops the whole sandbox (ADR 0037) | 2 |
| CPU | `nano_cpus` (default 0.5 CPU, max 2) | 3 |
| Processes | `pids_limit` (default 64, max 256); under gVisor a fork bomb stops the whole sandbox (ADR 0037) | 1 |
| Disk and files | tmpfs sizes, `fsize` ulimit 50 MB, `nofile` ulimit, no core dumps | 6 |
| Time | `timeout -s KILL` inside the sandbox **and** a watchdog in the worker that kills the container (ADR 0013) | 4 |
| Output | stdout + stderr capped at 1 MiB in total; output files capped at 20 files / 20 MiB | 5 |
| Own process namespace | no host PID/IPC (`ipc_mode=private`); `init` reaps zombies | 10, 22 |
| No Docker socket, no host mounts | nothing is mounted into sandboxes | 8, 9 |
| No secrets | the sandbox environment is a fixed list (`BASE_ENV`), plus proxy variables in allowlist mode | 8, Phase 8 injection demo |
| One run, one sandbox | sandboxes are never reused across runs; the pool only pre-creates them (ADR 0010, 0011) | 17, 22 |
| Sessions are single-tenant and serialized | a session belongs to one key; one run at a time (Redis lock, 409 otherwise) | 23 |

### 4.2 Network (ADR 0014, 0015, 0032, 0035)

| Control | How | Attack test |
|---|---|---|
| No network by default | `network_mode=none`: loopback only, no DNS | 11, 12 |
| Allowlist only through a proxy | each allowlist run gets its own `internal` network (no route out), shared only with Squid; `HTTP(S)_PROXY` point to it | 13, 14, 15 |
| Names checked before resolving | Squid `dstdomain -n` rejects unlisted names without a DNS lookup (no DNS exfiltration) | 13 |
| No private or metadata addresses | Squid refuses private, loopback, link-local (incl. `169.254.169.254`) and ULA destinations, even for allowed names (DNS rebinding) | 12 |
| Only ports 80/443, `CONNECT` only to 443 | Squid `Safe_ports`/`SSL_ports` | 13 |
| Host not reachable | run networks are created with `inhibit_ipv4`, so the host has no address on them | 16 |
| Runs cannot see each other | one network per run | 16 |

### 4.3 The API (A2)

| Control | Where | Test |
|---|---|---|
| API keys stored as SHA-256 only; shown once | `security.py`, ADR 0017 | integration `test_api.py` |
| Per-key rate limit (token bucket) and concurrency slots; 429 with `Retry-After` | Lua in Redis, ADR 0018, 0034 | `test_queue_workers.py`, Locust burst scenario |
| Request body cap (15 MiB), code cap (200 KiB), input files 20 / 10 MiB | middleware + pydantic | 21 |
| Path validation for input and output files (no `..`, no absolute, no NUL, length caps) | `sandbox/files.py` | 20 |
| Output tar extracted with `filter="data"` plus our own name, size and count checks | worker, ADR 0022 | 19 |
| Ownership checks: another key's run, file or session is a 404 | API routes | `test_api.py`, 17 |
| Output files served as `application/octet-stream` attachments with `nosniff` and a `sandbox` CSP (never rendered as HTML) | `routes_runs.py` | `test_api.py` |
| Logs never contain code, file contents or full keys (only an 8-character prefix) | structlog calls | code review |

### 4.4 Availability and cleanup

- Bounded worker concurrency, per-key slots and the allowlist semaphore keep one
  tenant from taking every sandbox.
- At-least-once queue with conditional database writes (ADR 0009): a dead worker's
  runs are retried once or marked `worker_lost`.
- The reaper removes containers, networks, slots and queue consumers left by dead
  workers or crashes (chaos tests in `test_queue_workers.py` and
  `test_pool_sessions.py`).

## 5. Accepted risks and honest limitations

- **Shared kernel under runc.** Every control above relies on the Linux kernel. A
  kernel bug reachable through the allowed system calls could let code escape a
  `runc` container. gVisor (`runsc`) puts a user-space kernel in between and is
  supported (`SAFERUN_RUNTIME=runsc`), but on the Windows + Docker Desktop machine
  this project was built on, it could not be installed (ADR 0033). The CI workflow
  runs the stack suites on `runsc` on GitHub's Ubuntu runners, where the whole
  attack suite passes (ADR 0037 lists how gVisor behaves differently). The price
  is speed on system-call-heavy work (about 3.9x slower for many small files,
  docs/BENCHMARKS.md). Firecracker microVMs would be stronger still (future work).
- **The worker holds the Docker socket**, which is equivalent to root on the host.
  The worker is trusted, never executes user code, and runs as a non-root user with
  only the socket's group. Anyone who compromises the worker owns the host. Rootless
  Docker would reduce this (future work).
- **Hardware side channels** (Spectre-style, cache timing) are out of scope.
- **Allowlisted domains are trusted destinations.** Code in allowlist mode can send
  data to any allowlisted domain. Keep the list short; never allowlist a domain where
  anyone can publish (a code host, a paste site). Domain fronting through a CDN that
  serves an allowlisted name is also possible: the proxy checks the name in
  `CONNECT`, not the TLS SNI or the HTTP `Host` inside the tunnel.
- **Sessions keep state on purpose.** Background processes and files persist between
  runs of the same session (same tenant) and die with the session.
- **`/metrics`, `/healthz` and `/readyz` have no auth.** They expose no secrets or
  tenant data, and compose binds the API to `127.0.0.1`. Put them behind a firewall
  or a token before exposing the API beyond the host.
- **No TLS in compose.** Run SafeRun behind a TLS-terminating reverse proxy if it is
  reachable from other machines. Never expose it publicly without auth.
- **Single host.** If the host dies, in-flight runs are lost; on restart they are
  retried or marked `worker_lost`.
- **Capacity is bounded by container creation.** Per-key limits stop one key from
  taking every slot, but many keys at their limits together can still exceed what
  the host can start: on the build laptop, sustained throughput topped out at about
  20 runs a minute and cold starts grew to 27 s under saturation
  (docs/BENCHMARKS.md, load tests). Runs then wait; they are not dropped. There is
  no global admission control beyond worker concurrency.
- **Grafana anonymous viewers** (observability profile) can see the dashboard. It is
  bound to `127.0.0.1`.
- **Timing of the Docker Desktop VM.** Isolation does not depend on it, but some
  timeouts in tests were sized for it (documented in the tests).
