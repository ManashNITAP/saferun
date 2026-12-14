# ADR 0007: Queue message carries only `run_id`

- Status: accepted (Phase 3) · Spec: D7

## Context
A job needs code, files, limits and options. Where should they live?

## Decision
The stream message is `{kind: "run", run_id: "<uuid>"}`. Code and limits are in the
`runs` row; input files are in the blob store, listed in `run_files`. The worker
loads everything by id after claiming the run.

## Consequences
- One source of truth: a cancel, or a status change made by recovery, is seen by
  the worker because it always reads the current row (the claim is a conditional
  `UPDATE ... WHERE status='queued'`).
- Messages are tiny (~60 bytes), so the stream stays small even with a backlog,
  and no code or file content ever sits in Redis (which is not encrypted at rest
  and is easy to dump).
- Cost: one extra database read per job, which is negligible next to a container
  start.
- Order of writes matters: the API commits the run row and blobs **before**
  `XADD`, so a worker can never receive an id that does not exist yet. If `XADD`
  fails, the run is marked `error/enqueue_failed` and the client gets 503.
