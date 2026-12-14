# ADR 0029: Session sandboxes are created by a queued job

- Status: accepted (Phase 4) · New decision while building (SPEC 8.10 asks for one)

## Context
`POST /v1/sessions` must create a long-lived container. The API has no Docker
access (ADR 0005), so a worker has to do it. SPEC 8.10 offers two options: enqueue
a job, or a dedicated worker endpoint.

## Options
1. **Queue job** `{kind: session_create, session_id}` on the same stream as runs.
2. A small HTTP endpoint on each worker that the API calls.

## Decision
Option 1. The API inserts a `starting` row and enqueues the job; any worker creates
the container (session limits, network `none`, labels `saferun.kind=session`,
`saferun.session_id`) and flips the row to `active` with a conditional update. The
request waits up to 30 s for that (normally a few seconds) and returns 201, or 202
with `status: starting` if it takes longer. `DELETE` marks the row `closed` at once
and enqueues `session_close`.

Rules that keep it correct:
- Both jobs are idempotent, so queue recovery just runs them again.
- If the row is no longer `starting` when the container is ready (closed
  meanwhile), the worker destroys its container again.
- The reaper removes session containers whose row is not open, sessions stuck in
  `starting` for 2 minutes, and duplicates (an active row pointing to a different
  container, possible after a retried create).
- Open sessions per key are capped at `max_concurrent`. The key's row is locked
  (`SELECT ... FOR UPDATE`) while counting, so concurrent creates cannot overshoot.

## Consequences
- No new network path into workers, no service discovery, one recovery mechanism
  for everything.
- Creating a session takes one queue hop plus a cold container start (seconds).
- Sessions run on the same stream as runs. A backlog of runs delays session
  creation; acceptable at this scale.
