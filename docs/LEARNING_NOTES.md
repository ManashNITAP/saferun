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
