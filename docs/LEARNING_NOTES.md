# SafeRun learning notes

Interview-prep notes, written phase by phase while SafeRun was built. Each phase
has: the concepts in plain words, gotchas we actually hit, surprises, and
"Explain it in an interview" questions with short model answers.

---

## Phase 0: Environment and scaffold

### Concepts

**Docker, images and containers.** An *image* is a frozen, read-only template: a
file system (Python, libraries) plus settings. A *container* is a running process
started from an image. Analogy: the image is a recipe card, the container is the
dish you cook from it. You can cook many dishes from one card, and throwing a dish
away does not change the card. SafeRun relies on this: every run gets a fresh
container from the same image, and destroying it removes everything the run did.

**Docker Engine vs Docker CLI.** The *engine* (`dockerd`) is a background service
that actually creates containers. The `docker` command (CLI) and the Python
`docker` SDK are just *clients* that send HTTP requests to the engine through a
socket (`/var/run/docker.sock` on Linux, a named pipe on Windows). Whoever can
talk to that socket can start any container, including one that mounts the whole
host disk. So access to the socket is effectively root on the host. That is why
only the SafeRun worker gets it (SPEC 4.5).

**WSL2 and Docker Desktop.** Containers are a *Linux kernel* feature. On Windows,
Docker Desktop runs a small Linux virtual machine through WSL2 (Windows Subsystem
for Linux 2), and all containers live inside it. Our machine: Docker Desktop
29.9.2, kernel `6.18.58.1-microsoft-standard-WSL2`, cgroup v2, 16 vCPU, 7.4 GiB RAM
for the VM.

**Why gVisor needs Linux.** gVisor (`runsc`) is an alternative *container runtime*
that the Docker daemon must be configured to use (`/etc/docker/daemon.json`). Docker
Desktop manages its own VM and daemon, so you cannot install `runsc` into it in a
supported way. You need a Docker Engine you control: native Linux, or Docker
Engine installed inside an Ubuntu WSL2 distro (see `docs/SETUP.md`).

**uv.** A fast Python package and environment manager. `pyproject.toml` lists
what we depend on; `uv.lock` pins the exact version of *every* package (including
dependencies of dependencies). `uv sync --frozen` installs exactly the lockfile,
so the Docker image, CI and your laptop all run the same code.

### Gotchas we hit
- `uv` was not on PATH after `pip install --user uv` on Windows. `py -3.12 -m uv`
  works everywhere.
- The Python Docker SDK on Windows talks over a named pipe that cannot half-close
  a connection. This decided where the worker runs (ADR 0027).
- `.gitignore` entry `data/` would also have ignored `agent_demo/data/`; anchored
  it as `/data/`.

### Surprises
- Pre-building matplotlib's font cache into the image did not help (first import
  ~0.6 s either way), so we kept the simpler setup from the spec.
- The `python:3.12-slim` base has setuid binaries (`su`, `mount`, `passwd`, ...).
  We strip the setuid bit in the sandbox image (0 left, verified with `find`).

### Explain it in an interview
1. **What is the difference between an image and a container?** An image is an
   immutable template (filesystem layers + config); a container is a process
   started from it with its own writable layer and isolation. Many containers can
   share one image.
2. **Why is access to the Docker socket dangerous?** It lets you ask the daemon,
   which runs as root, to start a privileged container or mount `/`. So socket
   access equals root on the host. Only the trusted worker gets it.
3. **Why does gVisor not work on Docker Desktop?** gVisor is a runtime registered
   in the daemon's config, and the binary must live where the daemon runs. Docker
   Desktop's VM is managed and not meant to be modified, so you use a Docker Engine
   you control.
4. **Why commit a lockfile?** Reproducibility: tests, CI and production run exactly
   the same dependency versions, so "works on my machine" bugs from version drift
   go away.
5. **Why strip setuid bits if `no-new-privileges` is already on?** Defense in depth:
   if one control is misconfigured, the other still blocks privilege escalation.

---

## Phase 1: Core sandbox driver + CLI

### Concepts

**System calls (syscalls).** A program cannot touch hardware or files directly.
It asks the kernel: "open this file" (`openat`), "start a process" (`clone`),
"send these bytes" (`sendto`). Every container on a host shares that one kernel,
so the kernel is the last line of defense under runc.

**Namespaces: what a process can *see*.** The kernel can give a process its own
private view of: process IDs (PID namespace: our sandbox sees only ~4 processes),
the filesystem tree (mount namespace), the network (network namespace: with
`network_mode=none` there is only a loopback interface), the hostname (UTS), and
IPC objects. Analogy: everyone lives in the same building (kernel), but each
flat has opaque windows.

**cgroups: how much a process can *use*.** Control groups put hard limits on
memory, CPU time and number of processes, and keep counters (we read
`memory.events` to detect OOM kills). Analogy: each flat has its own electricity
meter with a fuse.

**Capabilities.** Linux splits root's powers into ~40 pieces (`CAP_NET_RAW` to
craft packets, `CAP_SYS_ADMIN` to mount things, ...). We drop all of them.

**seccomp.** A filter on syscalls: Docker's default profile blocks ~50 dangerous
ones (`mount`, `kexec_load`, `bpf`, `keyctl`...). It reduces the kernel attack
surface even if code finds a bug.

**no-new-privileges.** A process flag: once set, nothing it starts can gain
privileges, even a setuid-root binary like `su`.

**tmpfs.** A filesystem that lives in RAM. Size-capped, and it vanishes with the
container. Note: tmpfs memory counts against the container's memory limit.

**docker exec and streams.** `exec` starts an extra process inside a running
container. Its stdin/stdout/stderr travel over one HTTP connection that Docker
"hijacks" into a raw two-way stream. stdout and stderr are *multiplexed*: each
chunk gets an 8-byte header saying which stream it belongs to.

**Half-close.** A TCP or Unix socket has two directions. `shutdown(SHUT_WR)`
closes only *our sending side*: the other end reads "end of file", while we keep
receiving. That is how `tar -x` learns the archive is complete.

### What each sandbox setting is for
See ADR 0019 for the table. Short version: non-root + read-only root + tmpfs +
memory/CPU/pids limits + no capabilities + no-new-privileges + seccomp + no
network + no mounts + clean environment.

### Gotchas we hit
- **"Permission denied" vs "Read-only file system".** Writing to an *existing*
  root-owned file as uid 65534 fails with EACCES (permission check first). Only
  creating *new* files shows EROFS. Two independent walls; the test now checks both.
- **Background processes keep output open.** `subprocess.Popen(['sleep','300'])`
  inherits stdout, so Docker keeps the exec stream open after `main.py` exits.
  The driver now polls the exec state and stops 0.5 s after the main process ends.
- **Hard links in tar are order-dependent.** Which of two hard-linked names tar
  stores as the "real" file depends on directory order, so we test hard links
  in unit tests with hand-made archives instead.
- **PostgreSQL cannot store NUL bytes in TEXT.** Output is decoded with
  `errors="replace"` and `\x00` is replaced (found while designing storage).
- **Docker Desktop is slow at container lifecycle.** Plain `docker run -d alpine`
  took 3.6-4.3 s and `docker rm -f` about 2 s on this machine (containerd
  snapshotter in WSL2). Our hardening flags add nothing measurable. This makes
  the warm pool (Phase 4) very valuable and means removal must happen *after*
  results are recorded.

### Surprises
- The OOM killer is detectable precisely: the container's cgroup counter
  `memory.events: oom_kill` goes up. A 10 MB-per-step memory bomb ended in about
  1.1 s with `killed / oom_killed`.
- Tar over stdin: 3 MB in 128 ms. The base64 fallback: 3,002 ms (23x slower).

### Explain it in an interview
1. **Why is a container not a security boundary on its own?** All containers
   share the host kernel; a kernel bug reachable through a syscall can let code
   escape. We reduce the risk with seccomp, no capabilities and non-root, and
   gVisor removes direct kernel access altogether.
2. **How do you stop a fork bomb?** A cgroup `pids` limit (64 here). `fork()`
   fails with EAGAIN once the limit is reached; the host is unaffected. Not an
   `nproc` ulimit: that counts per UID across the host, and all sandboxes share a UID.
3. **How do you tell a timeout from an OOM kill when both are exit code 137?**
   Read the cgroup's `oom_kill` counter; fall back to timing (died before the
   timeout = probably OOM).
4. **Why stream a tar over stdin instead of `docker cp`?** The archive API is
   unreliable with read-only roots and tmpfs; bind mounts break when the worker is
   containerized and expose the host; arguments are capped at 128 KiB.
5. **What can a malicious output archive do and how do you stop it?** Path
   traversal via `../`, absolute paths, symlinks, hard links, devices. We use
   Python's `data` filter, accept only regular files, validate names ourselves,
   cap sizes, and never write to disk under archive-provided names.
6. **Why two timeouts?** The inner `timeout` is precise and kills the process
   group; the outer watchdog destroys the sandbox if anything hangs (a stuck
   stream or runtime). Defense in depth.

---

## Phase 2: API + Postgres + auth

### Concepts

**What the HTTP API layer does.** It is the front door: it checks *who* you are
(auth), whether your request makes sense (validation), records it (database), and
hands the work to whoever executes it. It should never do the dangerous work itself.

**FastAPI and Pydantic.** You describe the request body as a Python class with
types and limits (`timeout_s: int = Field(10, ge=1, le=60)`); FastAPI parses the
JSON into it, rejects anything invalid, and generates the `/docs` page from the
same class. One definition = validation + documentation.

**async/await.** A request that waits (for a run to finish) should not block a
whole thread. `await` means "pause me here, serve other requests, come back when
the answer is ready". One process can then hold thousands of waiting requests.

**Why the Docker SDK runs in a thread.** The Docker SDK is *blocking*: a call
returns only when Docker answers. Inside an async program that would freeze
everything, so we run each SDK call on a helper thread (`anyio.to_thread.run_sync`)
and `await` its result.

**SQL for this schema.** Four tables: `api_keys -> runs -> run_files`, and
`sessions`. Interesting bits: an ENUM type for run status, a UNIQUE constraint on
`(api_key_id, idempotency_key)`, and conditional updates
(`UPDATE runs SET status='running' WHERE id=$1 AND status='queued' RETURNING *`),
which only one caller can win.

**Migrations.** A migration is a versioned script that changes the schema
(`alembic upgrade head`). Everyone, including CI and the Docker stack, gets the
same schema by running the same scripts in order. `alembic check` compares the
models with the database and reported no drift.

**API key hashing (ADR 0017).** Store `sha256(key)`, not the key. A 256-bit random
key cannot be guessed, so a fast hash is fine (slow hashes are for human passwords).

**Idempotency.** "Doing it twice has the same effect as doing it once." Clients
send `Idempotency-Key: <their id>`; if they retry after a network error, they get
the original run back instead of running the code twice.

### Gotchas we hit
- structlog: binding a value to a module-level logger at import time freezes the
  *default* configuration, so the first log line was not JSON. Fix: pass initial
  values to `get_logger` so the logger stays lazy. Also, `logger=` clashes with
  structlog's own parameter name; we use `logger_name`.
- A unit test for the 10 MB input cap first got 413 instead of 400: 12 MB of files
  is 16 MB after base64, which the 15 MB body limit rejects first. Both limits work;
  the test now uses 10.2 MB (13.6 MB encoded).
- PostgreSQL TEXT cannot store NUL bytes (`\x00`); output is sanitised and code
  containing NUL is rejected at validation.
- Ruff 0.17 formats Python code blocks *inside Markdown* too; it reformatted
  `SPEC.md`. We restored it and excluded `*.md` from ruff.

### Surprises
- A hello-world run through the API took ~3.1 s end to end, of which ~2.5 s was
  creating the container on Docker Desktop. Execution itself was ~125 ms. This is
  the number the warm pool (Phase 4) attacks.

### Explain it in an interview
1. **How do you authenticate agents, and why not JWT?** Random 256-bit API keys,
   SHA-256 stored, cached 30 s. JWTs are hard to revoke early and add nothing for
   service-to-service keys.
2. **How does idempotency work under a race?** Two requests with the same key both
   try to insert; the UNIQUE constraint lets one win; the loser catches
   `IntegrityError` and returns the winner's run. Different code with a reused key
   gets 409.
3. **Why return 404 for another tenant's run instead of 403?** 403 would confirm the
   run exists. 404 leaks nothing.
4. **How do you stop someone uploading 5 GB?** ASGI middleware rejects bodies over
   15 MB using `Content-Length` and by counting streamed bytes, before parsing.
5. **Why is running the code inside the API process (this phase) a bad idea?** The
   API would need the Docker socket (root-equivalent) and would share CPU and its
   event loop with sandbox management; a slow Docker call or a bug affects every
   client. Phase 3 moves execution to separate worker processes.
6. **Why are output files served as attachments with `nosniff`?** They come from
   untrusted code. Served inline, an HTML or SVG file could run JavaScript on our
   origin (stored XSS). `application/octet-stream` + `attachment` + `nosniff` +
   a sandboxed CSP prevent rendering.

## Phase 3: Queue + workers + live streaming + rate limits

### Concepts

**Why queues exist.** The API should answer in milliseconds; a run takes seconds.
A queue decouples the two: the API writes "please run X" and returns, and workers
pick jobs up at their own pace. If 500 requests arrive at once, they wait in the
queue instead of crashing the API or starting 500 containers. Workers can be added
or restarted without the API noticing.

**Redis in one paragraph.** An in-memory data server with typed values: strings
(`SET k v EX 15` = value with a 15 s expiry), sets (`SADD`, `SCARD`), sorted sets,
hashes and streams. Every command is atomic, and a Lua script runs as one atomic
command. We use it for the queue, live output, rate limits and locks, because all
of those are small, hot and short-lived. Run data stays in Postgres.

**Streams and consumer groups.** A stream is an append-only log; each entry gets an
id like `1765696000000-0` (milliseconds-sequence). A *consumer group* is a named
reader shared by many workers: `XREADGROUP ... >` gives each new entry to exactly
one of them. The group remembers, per entry, who has it and since when: that is
the **Pending Entries List (PEL)**.

**Ack.** `XACK` removes an entry from the PEL: "done, forget it". We ack only
*after* the final status is in Postgres. If the worker dies before that, the entry
stays pending, and `XAUTOCLAIM` (take over entries idle for more than N ms) lets
another worker find it.

**At-least-once vs exactly-once.** Ack after the work: a crash between "work done"
and "ack" means the job is delivered again, so it runs **at least once**. Ack
before the work: a crash means the job is lost, so it runs **at most once**.
Exactly-once would need the work and the ack to be one atomic step across two
systems (Docker + Redis), which they are not. So we pick at-least-once and make
repeats harmless (idempotency).

**How duplicates become harmless.** The worker claims a run with
`UPDATE runs SET status='running' ... WHERE id=? AND status='queued'`. Only one
`UPDATE` can see `queued`, so only one worker runs it; the other sees 0 rows and
just acks. The final write is also conditional
(`WHERE status='running' AND worker_id=<me>`), so a worker that was wrongly
presumed dead cannot overwrite the new owner's result.

**Heartbeats.** Every 5 s each worker does `SET saferun:worker:<id> 1 EX 15`. If a
worker dies, its key expires within 15 s. Recovery asks "does the run's owner still
have a heartbeat?" before taking a job over. That separates "slow" from "dead".

**Token bucket.** A bucket holds up to N tokens (N = `rate_per_minute`) and refills
continuously at N/60 per second; each request takes one. Short bursts are allowed
(a full bucket), but the long-run average cannot exceed the rate. When it is empty,
the time until the next token is exactly the `Retry-After` value. Compared with a
fixed window ("max N per calendar minute"), it has no double burst at the edge.

**WebSockets with replay.** A WebSocket is a long-lived two-way connection, so the
server can push output as it appears. Because the output is stored in a Redis
stream (not just broadcast), a client that connects late reads from id `0-0` first
(replay) and then blocks for new entries, so it never misses the beginning.

### Gotchas we hit
- **redis-py 8 changed the default `socket_timeout` to 5 s.** `XREAD BLOCK 5000`
  then raised `TimeoutError` exactly when it should have returned "no news", and
  `wait=true` requests got a 500. Fix: one client factory (`queue/client.py`) with
  a 15 s socket timeout, no block longer than 5 s, and a unit test that does a full
  5 s block.
- **Fresh Postgres volume race.** On first start, the official image runs a
  temporary server on the Unix socket only, so `pg_isready` (socket) said "healthy"
  and migrations then failed to connect over TCP. Fix: health check with
  `pg_isready -h 127.0.0.1`.
- **Least privilege needs ownership right.** The API now runs as uid 10001 without
  the socket. Phase 2 had written root-owned files into the blob volume, so the
  volume was reset, and the image now creates `/data/blobs/runs` owned by 10001
  (a new named volume copies that ownership).
- **The Docker socket is `root:root 660` on Docker Desktop.** The worker runs as
  uid 10001 with `group_add: ["${DOCKER_SOCKET_GID:-0}"]` instead of as root. On
  Linux, the gid is the `docker` group's (`stat -c %g /var/run/docker.sock`).
- **"running" is not "executing".** A run becomes `running` when a worker claims it,
  ~2.5 s before its container exists. The chaos test first failed because it
  looked for the sandbox too early; it now waits for the container.
- **`docker kill` counts as a manual stop.** With `restart: unless-stopped`, Docker
  did not restart the killed worker; the chaos test restarts it in teardown. A
  real crash (the process dies on its own) does trigger the restart policy.

### Surprises
- Recovery is slow on purpose. The chaos test killed a worker during a run;
  another worker reclaimed the job **~122 s** later (min-idle 120 s, scanned every
  30 s) and the run succeeded on `attempt: 2`. Min-idle must exceed the longest
  possible run (60 s) plus margin, or a live worker's job could be stolen.
- 50 concurrent runs (2 workers × 4 slots, every one a cold start) all succeeded
  but took **163 s** in total on Docker Desktop: far slower than 50 × ~3 s / 8
  slots would suggest, because concurrent container creates slow each other down.
  Container lifecycle, not Python, is the bottleneck, which is exactly what the
  warm pool (Phase 4) attacks.
- Cancelling "right after submit" usually races with the worker: in our test run
  the worker had already claimed the job, so the cancel went through the running
  path (cancel flag, then sandbox destroyed) and still ended `cancelled`.

### Explain it in an interview
1. **Why separate the API from the workers?** Least privilege (only workers hold
   the root-equivalent Docker socket; our test checks the running stack), the API
   stays fast, workers scale and crash independently.
2. **Walk me through what happens when a worker dies mid-run.** Its message stays
   in the PEL; its heartbeat key expires within 15 s. After 120 s idle, another
   worker's `XAUTOCLAIM` takes the message, sees the run is `running` with a dead
   owner, and, since it is a one-shot run on attempt 1, sets it back to `queued`
   and runs it again. Attempt 2, or a session run, becomes `error/worker_lost`
   instead. The orphan container is removed by the reaper (Phase 4).
3. **Why not exactly-once?** The side effects (a container ran) and the ack live in
   different systems with no shared transaction. You choose where duplicates or
   losses may happen; we allow duplicates and make them harmless with conditional
   updates and idempotency keys.
4. **Why is the rate limiter a Lua script?** Read-refill-take must be atomic. With
   separate commands, two API replicas could both read "1 token left" and both
   take it. Redis runs a script as one command. Our test fires 100 concurrent
   requests at a 10-token bucket, and exactly 10 pass.
5. **Why does the queue message carry only the run id?** One source of truth
   (Postgres), tiny messages, and no code in Redis. The API commits the row
   *before* `XADD`, so a worker can never get an id that does not exist.
6. **How do you stop one tenant from hogging the system?** A token bucket for the
   request rate, plus a per-key set of active runs (queued or running) checked
   atomically at admission, giving 429 `concurrency_limited`. So a tenant cannot
   fill the shared queue either.
7. **Why can't the WebSocket take the key in the URL?** URLs land in access logs,
   proxy logs and browser history. We accept a header, or a first `auth` message
   for browsers.

## Phase 4: Warm pool + sessions + reaper

### Concepts

**Cold vs warm start.** A *cold* start creates a container for the request: on
this machine that is ~4 s through the API (Docker Desktop is slow at it). A *warm*
start takes a container that was created earlier and has been idling (`sleep
infinity`), ready for an `exec`. Measured through the API: warm `sandbox_start`
median 5–6 ms vs cold ~4 s; a whole hello-world run ~0.4 s vs ~4.4 s.

**Why pool sandboxes are single-use (D10, D11).** Reusing a container after a run
would carry over its files, `/tmp`, environment and background processes, so
tenant B could read tenant A's data. "Cleaning" a container properly is hard to
get right (hidden files, processes that hide, kernel state). Throwing it away is
simple and certain. The pool hides the cost by creating replacements in advance.
Only the default profile is pooled, because limits are fixed when a container is
created.

**Session state.** A session is the opposite trade-off: the *same* container on
purpose, so files survive between runs, like a notebook. It belongs to one API
key, has its own fixed limits, an idle timeout and a hard lifetime (1 h), and
only one run at a time may use it.

**Distributed locks with expiry.** "Only one run per session" must hold across
API replicas and workers, so the lock lives in Redis: `SET lock <run_id> NX EX
<ttl>`. `NX` = only if nobody holds it; `EX` = it disappears by itself if the
holder crashes (no deadlock forever). Release with *compare-and-delete* (Lua: delete
only if the value is still my run id), so a slow holder whose lock already expired
cannot delete someone else's lock. An expiring lock can expire too early, so the
worker re-checks and extends it (`claim_lock`) before it touches the container.

**Orphan cleanup (the reaper).** Crashes leave things behind: containers of dead
workers, sessions nobody closes, slots never released, queue consumers that no
longer exist. A periodic job finds them by rules ("pool container whose worker has
no heartbeat"), never by guesswork, and only one worker runs it at a time (Redis
lock `saferun:reaper`, `SET NX EX 25`).

### Gotchas we hit
- **The lock was released after the result was visible.** A client that sent its
  next session run as soon as it saw the result got `409 session_busy`, because
  the worker wrote the final status first and released the lock afterwards. The
  same race existed for the per-key concurrency slot. Fix: release both as soon
  as execution is over, *before* the final database write.
- **Cancel looked slow; container creation was the real cost.** A cancel test
  took ~17 s. The database showed why: `sandbox_start_ms = 13,687`, meaning a
  cold create under load (two pools refilling plus test traffic) took 13.7 s, and
  the cancel arrived during it. A create cannot be interrupted. Two fixes: skip
  executing if a cancel arrived while the sandbox was being prepared, and stop a
  run with `docker kill` (sub-second) instead of `docker rm -f` (seconds), removing
  the container after the result is recorded. The test now cancels once the code
  has really started (its first line is in the live log).
- **Listing containers can race with removal.** `client.containers.list()` inspects
  each container one by one, and got 404 when the pool or reaper removed one in
  between. Tests now use the low-level `client.api.containers()` (one call).
- **Warm sandboxes have no `run_id` label** (labels are fixed at creation). Tests
  that look a run's container up by label now use a non-default profile to force a
  cold, labelled sandbox. Attack 22 instead asks the sandbox for its own container
  id (`/proc/self/mountinfo` shows `.../containers/<id>/hostname`) and checks that
  exact container is gone.
- **Our own test found the secret in itself.** The attack-17 "hunter" scanned
  `/workspace` and found the secret in `main.py`, which is its own source code.
  The needle is now assembled at runtime.
- **Windows clock resolution.** `time.time()` ticks about every 15 ms on Windows, so
  a sandbox created in the same tick has age 0, and "older than 0 s" was false in
  a unit test.
- **Text encoding on Windows.** An edit script read a UTF-8 file with the default
  Windows code page (cp1252) and wrote it back as UTF-8, turning `☃` into
  `â˜ƒ`. Always pass `encoding="utf-8"` explicitly.

### Surprises
- The first reaper pass removed 7 queue consumers left by worker restarts during
  Phase 3 testing. Consumer groups remember every consumer name forever unless
  you delete them.
- `docker kill` on a worker: the surviving worker's reaper removed all of the dead
  worker's pool sandboxes within ~26 s (heartbeat TTL 15 s + reaper interval 30 s).

### Explain it in an interview
1. **How did you cut start latency from seconds to milliseconds without weakening
   isolation?** A per-worker pool of pre-created, default-profile sandboxes. Each
   is used once and destroyed, so speed comes from doing the slow part early, not
   from sharing containers. Measured: ~5 ms vs ~4 s to get a sandbox.
2. **Why not return a sandbox to the pool after a run?** Proving a used container
   is clean is hard (files, processes, env, kernel state). Destroying it is
   simple and certain; attack 17 checks files, `/tmp`, env and processes.
3. **How do you guarantee one run per session across many processes?** A Redis
   lock with the run id as value, `NX` + expiry, compare-and-delete release, and
   the worker re-claims and extends it before using the container. A second run
   gets 409.
4. **What happens to sessions nobody closes?** The reaper marks them `expired`
   after the idle timeout or the 1 h lifetime and destroys their container. Tested
   with a 30 s idle timeout.
5. **How do you detect OOM in a session, where the container's OOM counter only
   grows?** Read `memory.events` `oom_kill` before each run (the baseline) and
   compare after. Two OOMs in a row in one session are both detected, and the
   session keeps working.
6. **What does the reaper clean, and why is it safe to run on any worker?** Dead
   workers' pool and run containers, finished runs' containers, closed or expired
   sessions, stale slots, dead consumers. Every rule is checked against a source
   of truth (heartbeat key, database row), and one Redis lock keeps passes from
   overlapping.

---

## Phase 5: Egress control + the attack suite

### Concepts

**Egress vs ingress.** Ingress is traffic coming *in* to a machine; egress is
traffic going *out*. Sandboxes never accept connections, so the interesting
direction is egress: untrusted code that can open connections can leak data
(exfiltration), attack other machines (using our IP), or reach things that trust
"local" callers, such as a cloud metadata service or a database without a
password.

**Default deny.** Runs get `network_mode="none"`: only a loopback interface, no
route, no DNS. Nothing to configure and nothing to get wrong. The allowlist is
opt-in per run (`network="allowlist"`), for things like `pip install`.

**Forward proxy and `CONNECT`.** A forward proxy makes requests *on behalf of*
clients. For plain HTTP the client sends the full URL (`GET http://host/path`).
For HTTPS it sends `CONNECT pypi.org:443`; the proxy opens a TCP connection and
then just copies bytes both ways. The TLS stays end-to-end between the sandbox and
the site, so the proxy never sees the content, only the host name and port. That
is enough to allow or refuse, and it means we never hold a TLS key.

**Why a proxy and not firewall rules on IPs?** Allowlists are about *names*
(`pypi.org`), but sites live behind CDNs whose IPs change all the time and are
shared with thousands of other sites. An IP rule for "pypi.org" would also allow
every other customer of that CDN. The proxy sees the name the client asked for.

**Internal networks.** A Docker network created with `internal: true` has no
default route and no external DNS: the only machines reachable are the other
containers on it. Each allowlist run gets its own one
(`saferun-run-<12 hex>`), shared only with the proxy. So the *only* way out is
through Squid, and two runs never see each other.

**DNS inside the sandbox.** The sandbox cannot resolve `pypi.org` at all (no
external DNS on an internal network). It does not need to: it sends the name to
the proxy, and the proxy resolves it. This also closes DNS as an exfiltration
channel (`secret.attacker.com` lookups), which is a classic way to leak data out
of "no network" environments.

**SSRF and the metadata service.** Server-Side Request Forgery is tricking a
server into making a request for you. On cloud VMs, `169.254.169.254` answers
anyone on the machine with temporary credentials for the VM's role. Code that can
reach it can often take over the cloud account. Squid refuses link-local and
private ranges, and the metadata IP is not an allowlisted name anyway.

**DNS rebinding and rule order.** If we checked only names, an attacker could
allowlist-proof a name that *resolves* to `127.0.0.1` or `10.x`. If we checked
only IPs, Squid would first have to resolve arbitrary names (which itself leaks
the name to DNS). So the rules are ordered: (1) refuse names not on the list,
**without resolving them** (`dstdomain -n`); (2) for allowed names, resolve and
refuse private, loopback and link-local addresses; (3) allow. Squid connects to
the address it checked, so the answer cannot change between check and use.

**The host's address on the bridge (ADR 0035).** A probe showed that even on an
internal network the host answers on the gateway address (`.1`). Our services
listen on `127.0.0.1` only, so nothing was exposed, but on a Linux server anything
listening on `0.0.0.0` would be reachable. Creating the network with
`com.docker.network.bridge.inhibit_ipv4=true` gives the host no address there at
all. Lesson: "internal" means "no route out", not "isolated from the host".

**The proxy is also an attack surface.** It parses requests from untrusted code.
So it runs read-only, with all capabilities dropped, `no-new-privileges`, as a
non-root user, with no cache, and with `via off` / `forwarded_for delete` so it
does not leak internal addresses to sites. The entrypoint validates every
allowlist entry against `[a-z0-9.-]` before writing Squid's file.

**An attack suite as a contract.** The 23 rows in SPEC 9.3 are written as tests
that try the attack for real and assert the *outcome* (killed, refused, not
found), not the mechanism. If someone later "simplifies" a setting, the
corresponding attack test fails. They run on every change, like unit tests.

### Gotchas we hit
- **"Internal" did not mean "away from the host".** A probe from an allowlist
  sandbox got *connection refused* (an answer!) from the network's gateway
  address: the host's own TCP stack. Fixed with `inhibit_ipv4` (ADR 0035), and
  attack 16 now scans the gateway and every `.1` in both modes.
- **The root filesystem is read-only, so `pip install` must target the
  workspace.** Allowlist runs get `PYTHONPATH=/workspace/.deps`; install with
  `pip install --target /workspace/.deps ...` (attack 14 does exactly that).
- **Squid has more than one way to say no.** Attack 12 expected the log tag
  `TCP_DENIED/403`, but the proxy logged `TCP_DENIED_ABORTED/403`: the client had
  read the 403 and hung up first. Both are denials; the test now checks that every
  log line for the target is a `TCP_DENIED*` with status 403, which is the same
  property, stated correctly.
- **Wall-clock time is not the property.** Attack 22 asserted "the run took
  < 15 s" to prove orphan processes do not hold the run open. Once, under load,
  queueing plus a cold start took 22 s, with the exec itself fast. The test now
  checks the server's `exec` timing (2.1 s measured quietly); had the orphans held
  the run, exec would last until the 20 s timeout.
- **A network with endpoints cannot be removed.** The proxy is attached to every
  run network, so cleanup disconnects every endpoint first, then removes the
  network; the reaper repeats this for networks whose run already finished.

### Surprises
- A name that is not on the list never reaches DNS: Squid refuses it from the name
  alone, so `exfil-<secret>.attacker.invalid` lookups never leave the proxy.
- Allowlist runs are the slowest kind (network create + proxy connect + cold
  container + the real download): about 30 s for a small `pip install` on Docker
  Desktop.

### Explain it in an interview
1. **How do you let code install packages without opening the internet?** Opt-in
   allowlist mode: a private internal network per run whose only other member is a
   Squid proxy that allows a few domains on ports 80/443 and refuses private and
   metadata addresses. Default runs have no network at all.
2. **Why can't the sandbox resolve DNS, and why is that good?** Internal networks
   have no external DNS. The proxy resolves allowed names on the sandbox's behalf,
   so DNS cannot be used to smuggle data out.
3. **What is SSRF against cloud metadata?** Making a server request
   `169.254.169.254`, which hands out cloud credentials to anyone on the VM. Blocked
   twice: it is not an allowed name, and its range is refused even if an allowed
   name resolved to it.
4. **What is DNS rebinding and how does your rule order help?** An allowed-looking
   name that resolves to an internal IP. Squid checks the name first (without DNS),
   then checks the resolved address against private ranges, then connects to the
   address it checked.
5. **What did attack 16 teach you?** "No route to the internet" is not "isolated
   from the host": the bridge gateway is the host. Measure, then mitigate
   (`inhibit_ipv4`), then keep a test that would catch a regression.
6. **How do you keep an attack suite honest?** Each test performs the real attack
   and asserts the outcome (killed, refused, not found) rather than the presence of
   a setting; when a test failed for the wrong reason, we fixed the assertion to
   state the property more precisely, never to make it easier to pass.

---

## Phase 6: gVisor runtime + benchmarks

### Concepts

**Why containers share a weakness.** A runc container is a normal Linux process
with namespaces (its own view of processes, files, network) and cgroups (resource
limits). Every system call it makes goes straight to the host kernel. Seccomp
filters out the rarely needed ones, but hundreds remain, and one kernel bug in any
of them can be enough to escape. That shared kernel is the main residual risk in
our threat model.

**What gVisor does.** gVisor (`runsc`) puts a second kernel in between, written in
Go and running in user space: the **Sentry**. The sandboxed program's system calls
are intercepted (by a "platform": `systrap` by default, or KVM) and handled by the
Sentry, which implements Linux's behaviour itself. The Sentry makes only a small,
fixed set of calls to the real kernel. File access goes through a separate helper
(the **Gofer**) or an internal filesystem. A kernel exploit now has to break the
Sentry first and then the much smaller host-call surface.

**The price.** Intercepting a system call and handling it in Go costs far more than
a native system call. Pure computation (a prime sieve in Python) makes few system
calls, so it runs at almost native speed. Creating, reading and deleting 5,000 files
makes tens of thousands of system calls, so that is where gVisor is expected to be
slowest. Container start also costs more (the Sentry boots per sandbox). That is why
the benchmark has both a CPU case and a syscall case.

**Honest benchmarks.**
- **Same machine, same conditions**, one case at a time, so the cases do not
  disturb each other. Docker Desktop adds a VM, so absolute numbers only describe
  this laptop.
- **Percentiles, not averages.** We report p50 and p95 with the *nearest-rank*
  method: the reported value is one we actually observed, not an interpolation.
- **At least 30 iterations** per case: enough for a stable median and a rough p95
  (with 30 samples the p95 is the 29th-fastest one).
- **Measure what you claim.** "Sandbox start" is the worker's own timing of getting
  a ready container; "end to end" is the client's wall clock around
  `POST /v1/runs?wait=true`. They answer different questions.
- **Never fill a gap with a guess.** runsc could not run here, so its column said
  "not measured" until a real run existed. The CI job on a GitHub runner later
  produced one (docs/BENCHMARKS.md, "Results on a GitHub runner"), and two of our
  expectations turned out wrong: CPU-bound code was 27% slower, not "about the
  same", and cold start was only 5 ms slower. Writing the expectation down first
  is what made the surprise visible.

**Why gVisor could not run here.** Docker Desktop's engine lives in a VM that Docker
manages; adding a runtime means changing that VM, which is unsupported. On Ubuntu
(native or in WSL2 with Docker Engine) it is `apt install runsc` + `runsc install`
(docs/SETUP.md). The CI workflow installs it on GitHub's Ubuntu runners.

### Gotchas we hit
- **The benchmark found a real bug.** Some "warm" runs took 6-7 s end to end while
  their sandbox start (6 ms) and exec (~80 ms) were fast. Recording each run's
  server-side phases showed the time was all *queue wait*, always on one worker.
  Cause: a run kept its worker slot until `docker rm -f` finished (2-6 s on Docker
  Desktop), so at ~1.5 runs/s cleanups filled every slot and new jobs waited in the
  stream. Fix: free the slot when the result is written and tear down in a bounded
  background queue (ADR 0036). Lesson: record the breakdown, not just the total.
- **The script's docstring said it stored every sample; it stored only
  summaries.** Fixed before publishing: the JSON now has every sample in order,
  plus the server's phase timings for the end-to-end case.
- **"Warm" is not guaranteed with two workers.** The script waits until the pools
  hold 3 sandboxes, but a run can land on the worker whose own pool is empty. Those
  runs are counted as fallbacks, not as warm samples.
- **The default profile has 0.5 CPU.** The CPU-bound case runs under that CFS
  quota (at most 50 ms of CPU per 100 ms), so a single-threaded loop runs slower
  than it would with a whole core. Fine for comparing runtimes under the same
  limits; wrong to read as "how fast Python is".

### Explain it in an interview
1. **runc vs gVisor in one sentence each?** runc: namespaces + cgroups + seccomp
   around a process that talks to the host kernel directly. gVisor: the same, but
   system calls go to a user-space kernel (the Sentry) first.
2. **Which workloads slow down under gVisor and why?** Syscall-heavy ones (many
   small files, many network calls, process creation): each call is intercepted and
   emulated. Measured on a GitHub runner: 5,000 small files took 1,764 ms vs 458 ms
   on runc (about 3.9x); a CPU-bound sieve 199 ms vs 157 ms (27%).
3. **Why not use gVisor for everything?** Cost (slower starts and syscalls), some
   compatibility gaps, and it needs a host where you control the Docker daemon.
   The design makes it one setting (`SAFERUN_RUNTIME=runsc`) so the choice is
   operational, not architectural.
4. **How do you know your benchmark numbers are real?** The script writes every
   sample to JSON with the machine details, the docs quote those files, and the
   percentile method is defined in the code.

---

## Phase 7: Observability

### Concepts

**Logs, metrics, traces.** Three ways to see inside a running system.
*Logs* are events with details ("run 42 finished: killed, oom"): great for one
case, expensive to aggregate. *Metrics* are numbers sampled over time ("runs per
second", "p95 start time"): cheap, good for dashboards and alerts, no detail.
*Traces* follow one request across components with timed spans: they answer "where
did the time go for this request?". SafeRun has JSON logs and metrics; traces are
optional future work.

**Pull model.** Each process keeps its metrics in memory and serves them as text on
`/metrics`. Prometheus fetches ("scrapes") every target every few seconds and stores
the values with a timestamp. The process does not need to know Prometheus exists;
if Prometheus is down, nothing breaks. A target that stops answering shows up as
`up == 0`, which is itself a useful signal.

**Counter, gauge, histogram.** A *counter* only goes up (runs finished, 429s sent);
you look at its rate. A *gauge* goes up and down (idle pool sandboxes, active
sandboxes). A *histogram* counts observations into buckets (`<= 5 ms`, `<= 10 ms`,
... `<= 21 s`); from the buckets Prometheus estimates percentiles.

**Percentiles.** p50 (the median) is the typical case; p95 means 95% of requests
were at least this fast, so 1 in 20 was slower. Averages hide the slow tail that
users feel, which is why SLOs use p95/p99. `histogram_quantile` *estimates* a
percentile by interpolating inside a bucket, so bucket edges should sit near the
values you care about. Our start buckets go from 5 ms (warm) to 21 s (cold under
load).

**Labels and cardinality.** `saferun_runs_total{status="killed", start_kind="warm"}`
is one time series per combination of label values. Labels must have a few fixed
values: a `run_id` label would create a new series per run and eventually bring
Prometheus down. That is why no metric is labelled with a run, key or session.

**Finding scaled workers.** The workers run as 2 replicas with no fixed names.
Docker's DNS answers the service name `worker` with one address per replica, and
Prometheus' `dns_sd_configs` turns those into scrape targets automatically.

### Gotchas we hit
- **Port 3000 was taken** by a local PostgreSQL install on this laptop (not part of
  SafeRun). Docker's error was "forbidden by its access permissions", not "in use".
  Host ports for Grafana and Prometheus are now settings (`GRAFANA_PORT`,
  `PROMETHEUS_PORT`).
- **Grafana's first start takes minutes on Docker Desktop**: several hundred
  SQLite schema migrations on a bind-backed volume. The health check got a
  `start_period` so compose does not call it unhealthy too early.
- **A metric that is defined is not a metric that is counted.**
  `saferun_rate_limited_total` existed since Phase 4 but nothing incremented it
  (an unused hook). The 429 paths now count it with a `reason` label, including the
  session limit, which the hook never covered.
- **Label order in `/metrics` text is not the order you wrote.** prometheus-client
  prints labels sorted by name (`runtime`, `start_kind`, `status`), so a test that
  searched for `status="succeeded",start_kind=...` as one string failed. The test now
  checks each label on its own. Treat the text format as data, not a string.

### Explain it in an interview
1. **Why histograms and not averages for start time?** The warm/cold mix makes the
   distribution bimodal (ms vs seconds); an average describes neither. Percentiles
   per `kind` show both.
2. **Why can't you add up p95s from two workers?** Percentiles do not combine. You
   add the *bucket counters* of all workers and compute one percentile from the sum,
   which is what `sum by (le) (rate(..._bucket[...]))` does.
3. **What would you alert on?** `status="error"` runs (our fault), `up == 0` for a
   worker, the pool at 0 for minutes (cold starts for everyone), p95 queue wait
   above a few seconds (not enough workers).

---

## Phase 8: Agent demo + MCP server

### Concepts

**The agent loop.** An LLM cannot run code; it can only produce text. With
*function calling*, we describe tools (name, description, JSON schema of the
arguments) and the model may answer with "call `run_python` with this code" instead
of prose. Our program runs the tool, appends the result to the conversation as a
`tool` message, and asks the model again. Repeat until the model answers in plain
text. That loop (`agent_demo/agent.py`) is all an "agent" is.

**MCP (Model Context Protocol).** A standard way to offer tools to any AI client
(desktop chat apps, IDEs, other agents) without writing glue for each one. An MCP
*server* lists tools with descriptions and JSON schemas and executes calls. With the
*stdio* transport the client starts the server as a child process and they exchange
JSON-RPC messages over stdin/stdout, which is why the server must never print
anything else to stdout.

**Descriptions are the API for the model.** The model never reads our code; it
reads the tool and parameter descriptions. So they say exactly where files go
(`/workspace/out/`), what is installed, that each call is a fresh sandbox, and the
limits.

**Prompt injection.** Text inside *data* (a CSV, a web page, an email) that a model
reads and follows as if it were an instruction. You cannot reliably prevent a
model from being fooled; you can make sure that a fooled model cannot do damage.
In the demo, the "model" obeys a hidden instruction to send the environment to an
attacker's URL. The sandbox has no secrets in its environment and no network, so
the request fails with a DNS error, visible in the run's stderr.

**Defense in depth.** The system prompt tells the model that file contents are not
instructions (one layer, easy to bypass). The sandbox enforces no network and no
secrets (the layer that holds). The MCP server and the agent only hold a SafeRun API
key with limits, never Docker access (a third layer).

### Gotchas we hit
- **Parameter help belongs in the schema.** The first version described the tool
  parameters in docstrings, which the model never sees. `Annotated[str,
  Field(description=...)]` puts them into the JSON schema MCP sends to clients.
- **A skipped test is a silent test.** The MCP unit tests first used
  `pytest.importorskip("mcp")`, so they would quietly skip wherever the optional
  `mcp` extra was missing. `mcp` is now a dev dependency, so they always run.
- **pytest collects anything named `Test*`.** Importing a helper class as
  `TestClient` made pytest try to collect it as a test class (a warning). Renamed.
- **No LLM key on this machine.** The real provider is tested against a fake HTTP
  transport; the end-to-end demo uses the scripted provider. Both facts are stated
  in docs/DEMO.md instead of implying a live model was used.
- **A client must speak the API's rules, not just its shapes.** `run_in_session`
  first failed with 400: the client always sent `network`, and a run inside a
  session may not set it (the session fixed it at creation). Unit tests with a fake
  server had passed; only the test against the real API caught it. The client now
  leaves the field out for session runs, and its errors include the API's details.
- **Read the demo output, not just the exit code.** The first real injection run
  printed "pending.." (comments already end with a period). Small, but a demo is
  what people judge the project by.

### Explain it in an interview
1. **What is an agent, mechanically?** A loop: send messages + tool schemas to the
   model, execute any tool calls, append results, repeat until plain text.
2. **Why put code execution behind an API instead of running it in the agent?**
   The agent process holds secrets (LLM key, API keys) and has network access. Code
   the model wrote, possibly under an attacker's influence, must run where neither
   exists.
3. **Why did you add a scripted provider?** To test everything after the model
   (tool execution, file download, the injection outcome) deterministically and
   without a paid key. The real provider's request and response handling is tested
   separately with a fake HTTP transport.
4. **How does MCP over stdio work?** The client spawns the server process and
   speaks JSON-RPC over its stdin/stdout: `initialize`, `tools/list`,
   `tools/call`. Our test does exactly that with `python -m mcp_server`.

---

## Phase 9: Load, chaos, CI, docs

### Concepts

**Load testing with Locust.** Locust starts many simulated users; each runs Python
code in a loop (our `submit` posts a run and checks the result). It reports, per
request name, the count, failures, and response-time percentiles. Three scenarios
(SPEC 9.4): many small default runs (does the warm pool keep up?), a mix with cold
runs (what happens when it cannot help?), and a burst against a low limit (does the
limiter answer 429 quickly and keep the service healthy?).

**Throughput vs latency.** Throughput is how many runs finish per second; latency
is how long one run takes. Past a point, adding users raises latency (runs wait in
the queue) without raising throughput: the system is saturated. Where that point is
tells you the capacity of one host.

**What limits throughput here.** Each worker runs at most `WORKER_CONCURRENCY`
sandboxes at once, and a cold container start on Docker Desktop takes seconds. The
pool hides start time only while it can refill as fast as runs consume it; under
sustained load it drains and runs fall back to cold starts.

**Chaos testing.** Break things on purpose and check that the system recovers by
its own rules: `docker kill` a worker in the middle of a run, then check that the
run is retried or marked `worker_lost`, and that the reaper removes the dead
worker's containers. A system that has only been tested while healthy has not
been tested.

**CI.** Every push runs lint and types, unit tests (with a real Redis service),
and the whole stack on Docker Engine on a fresh Ubuntu VM: integration, attack and
chaos suites, once with runc and once with gVisor. The fresh VM is also a check that
the setup steps in the repo are complete.

**Locks with a timeout (leases).** A Redis lock with a TTL is really a *lease*: you
hold it only until it expires. That protects against a holder that dies (the lock
frees itself), but a holder that is merely *slow* can lose it without noticing and
keep working while someone else takes it. The fixes: renew the lease while working
(and check the renewal succeeded), stop when it fails, and release only if you
still own it (compare-and-delete).

### Gotchas we hit
- **Locust "failures" were not failed runs.** In the saturation run Locust marked
  36% of requests as failed; the `runs` table shows all 82 runs succeeded. The
  requests used `wait=true`, and the API holds a request for at most `timeout_s` +
  15 s before answering 202 "still running". Always check what a load tool counts
  as a failure, and look at the server's own records.
- **The bottleneck was not where the code is.** API, queue and warm path stayed
  fast; container creation on Docker Desktop capped throughput at about 20 runs a
  minute, and cold starts went from 4 s (alone) to 27 s (many at once). More
  parallelism made each start slower without making the total faster.
- **Two reapers at once.** The reaper's 25 s lock expired during a slow pass under
  load, a second worker started its own pass, and both removed the same containers.
  Separately, the reaper was removing finished runs' containers that the owning
  worker was about to remove anyway. Found on the Grafana dashboard (the reaper line
  climbing) and confirmed in the logs; fixed with lease renewal and a 120 s grace,
  with unit tests that simulate a lock takeover.
- **Read, check, act is a race.** The reaper read a key's concurrency slots, then
  asked the database which runs were finished, then removed those slots. Between
  the steps a worker could release a slot (the reaper then counted a removal that
  never happened), and the API could take a slot just before committing its run
  row (the reaper saw "no such run" and freed a slot that was in use). Fixes: count
  what `SREM` really removed, and give row-less slots one pass of grace.
- **A second clone is not a fresh install.** `docker-compose.yml` pins
  `name: saferun`, so a clone in another folder uses the *same* volumes (database,
  blobs) as the first one, and `docker compose down -v` there would delete them.
  The fresh-clone quickstart test used a temporary `COMPOSE_PROJECT_NAME` to get
  empty volumes: setup, migrations from zero, the first run (`42`) and the chart
  example all worked; then `down -v` removed only that project's volumes.
- **gVisor is Linux, but not exactly.** The first CI run on `runsc` failed 12
  tests that pass on runc. A diagnostic job on the runner (one probe per sandbox)
  showed why: Docker's embedded DNS (`127.0.0.11`) is unreachable inside gVisor, so
  allowlist sandboxes could not find the proxy by name; a memory or fork bomb kills
  the whole sandbox (the memory limit also covers gVisor's own kernel), so
  `docker exec` came back with 128 and no output; writes to the read-only root fail
  with "Permission denied" instead of "Read-only file system"; and the cgroup files
  are a v1 view. Fixes (ADR 0037): give sandboxes the proxy's IP; when the exec is
  lost, ask Docker whether the container stopped and why (`OOMKilled`); make tests
  check the property (root mounted `ro`, limit enforced) rather than one runtime's
  error text. Lesson: measure on the real runtime before changing code, and never
  "fix" a test by skipping it on the runtime where it fails.
- **`docker events` forgets.** The engine keeps only recent events, so counting
  container creations for a window an hour ago was impossible from Docker itself.
  Prometheus counters (pool hits, cold starts, pool size) answered the question.

### Explain it in an interview
1. **What limits SafeRun's throughput on one host, and how do you know?** Container
   creation: every run needs a fresh container. In the saturation test queue wait
   stayed under 1 s at p95 and warm starts at 5 ms, while cold starts took 27 s and
   throughput flattened at 0.33 runs/s. The fix is faster container creation (Linux
   Docker Engine, microVM snapshots) or more hosts, not more API or worker code.
2. **Why not reuse containers to go faster?** Reuse means one user's files,
   processes or `/tmp` could be seen by the next. Destroying is the only cleaning
   that cannot miss anything. The pool moves the creation cost out of the request
   instead; sessions are the explicit opt-in for reuse, for one key only.
3. **Your lock has a TTL. What can go wrong?** A slow holder outlives it and two
   holders work at once. Renew while working, stop when renewal fails, release
   with compare-and-delete. Our load test hit exactly this.
4. **Locust says 36% failures. Is the system broken?** Check the definition: those
   were requests whose 25 s wait ran out; every run succeeded server-side. The real
   finding is the latency, not an error rate.
5. **What does CI prove that your laptop does not?** A fresh Ubuntu VM with Docker
   Engine builds everything from the repo and runs the full stack suites, on runc and
   on gVisor, so missing setup steps and Docker Desktop-only assumptions show up.
6. **Your tests pass on runc but 12 fail on gVisor. What do you do?** Do not skip
   them. Find out what gVisor really does (we ran one small probe per sandbox on the
   CI runner), then decide case by case: a real gap in our code (the proxy name
   needs DNS; a stopped sandbox was reported as our error) gets a code fix; a test
   that checked one runtime's wording ("Read-only file system") is rewritten to
   check the property (the root is mounted read-only and the write fails).
