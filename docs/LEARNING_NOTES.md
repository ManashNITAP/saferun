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
