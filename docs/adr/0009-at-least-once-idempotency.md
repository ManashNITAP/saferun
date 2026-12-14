# ADR 0009: At-least-once processing + idempotency

- Status: accepted (Phase 3) · Spec: D9

## Context
A worker can crash after finishing a run but before `XACK`, or while the run is
executing. Exactly-once delivery cannot be guaranteed across crashes; the useful
question is how to make repeats harmless.

## Decision
Accept at-least-once delivery and make every step safe to repeat:

1. **Client retries:** an optional `Idempotency-Key` header, unique per API key in
   Postgres. A retry returns the original run (same id, same result).
2. **Duplicate deliveries:** the worker claims with
   `UPDATE runs SET status='running', attempt=attempt+1 ... WHERE id=? AND status='queued'`.
   If no row changes, someone else has it, or it is already finished: ack and skip.
3. **Results from a presumed-dead worker:** `finish_run` updates only
   `WHERE status='running' AND worker_id=<me>`. A worker that was presumed dead and
   replaced cannot overwrite the new owner's result.
4. **Crash recovery (SPEC 8.5):** for a reclaimed message whose owner has no
   heartbeat: a one-shot run with `attempt < 2` is set back to `queued` and run
   again (safe: a no-network sandbox has no outside side effects); otherwise
   `error/worker_lost`. **Session runs are never retried**, because they change
   session state.

## Consequences
- A one-shot run may execute twice (once partly). That is visible as `attempt: 2`
  in the API response. The chaos test asserts exactly this.
- An `allowlist` run retried after a crash may repeat outbound requests. Accepted:
  only allowlisted package hosts are reachable (ADR 0014).
- The dead worker's sandbox is left behind. The reaper (Phase 4) removes
  containers whose `saferun.worker` label has no live heartbeat.
