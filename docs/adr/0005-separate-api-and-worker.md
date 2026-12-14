# ADR 0005: Separate API and worker processes

- Status: accepted (Phase 3) · Spec: D5

## Context
In Phase 2 the API ran each run itself in a background task. That forced the API
container to mount the Docker socket and run as root, so any API bug (a parsing
bug, a dependency CVE) was one step away from full control of the host.

## Options
1. One process does everything (FastAPI background tasks). Simple, but the API holds
   the Docker socket and slow Docker calls compete with request handling.
2. **Separate processes:** the API only validates, stores and enqueues; workers
   consume jobs and talk to Docker.

## Decision
Option 2. Compose runs `api` (no socket, uid 10001) and `worker` (2 replicas, the
only service with `/var/run/docker.sock`, uid 10001 plus the socket's group).
`tests/integration/test_queue_workers.py::test_only_workers_mount_the_docker_socket`
checks this against the running stack, so a later change cannot quietly undo it.

## Consequences
- **Least privilege:** the internet-facing process cannot reach Docker.
- The API stays responsive while workers spend seconds on container create/destroy.
- Workers scale on their own (`deploy.replicas`), and a worker crash does not take
  the API down (the chaos test kills one mid-run and the run still finishes).
- Cost: a queue, a recovery protocol and live-output plumbing (ADRs 0006, 0009,
  0016). `wait=true` now waits on the run's log stream instead of a local task.
- The socket is still root-equivalent for whoever holds it, so the worker is a
  trusted component that never runs user code (ADR 0020). Rootless Docker for the
  worker is future work.
