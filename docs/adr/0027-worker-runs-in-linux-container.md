# ADR 0027: Worker and tests run in Linux containers

- Status: accepted (Phase 0) · New decision

## Context
The project was built on Windows 11 with Docker Desktop. The Python Docker SDK
reaches Docker Desktop through a Windows named pipe. We checked the SDK source
(`docker/transport/npipesocket.py`): `shutdown()` on a named pipe simply
closes the whole connection. Our file upload (ADR 0012) needs a *half-close*:
"I am done sending, but I still want your reply". On a Unix socket that is
`socket.shutdown(SHUT_WR)`, and it works.

## Options considered
1. Run the worker on the Windows host and use only the slow chunked upload.
2. **Run the worker (and the integration test runner) in Linux containers** with
   `/var/run/docker.sock` mounted, where the socket is a real Unix socket.
3. Require users to install Linux.

## Decision
Option 2. `docker-compose.yml` runs the worker and a `tests` service in Linux
containers. The tar-over-stdin path is used there. The driver detects a named
pipe and falls back to chunked base64 upload, so `saferun-cli` still works
directly on a Windows host (slower for big files).

## Consequences
- Same behaviour on Linux, macOS and Windows hosts: the worker always sees Linux.
- The worker container gets the Docker socket, which is root-equivalent on the
  Docker host. That was already true by design (SPEC 4.5). The API container never gets it.
- Integration tests are run with `docker compose --profile test run --rm tests ...`.
