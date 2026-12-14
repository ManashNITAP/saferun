# ADR 0031: Small additions to the SPEC data model

- Status: accepted (Phase 2) · New decision

## Context
Implementing SPEC 8.3 exactly left a few things with nowhere to live.

## Decision
- `runs.pids`: the request may lower the process limit, and a cold start must
  know it.
- `runs.runtime` is written by the API with the configured runtime and overwritten
  by the worker when it claims the run with the runtime it actually uses.
- `sessions.memory_mb`, `sessions.cpus`, `sessions.pids`: limits are fixed when the
  session sandbox is created, so they must be stored with it.
- `sessions.error_reason`, `sessions.closed_at`, and a `starting` status for the
  time between the API accepting a session and a worker creating its sandbox.
- Extra indexes: `run_files (run_id, direction)`, `sessions (status)`.

## Consequences
- One migration (`0001_initial`) creates everything; `alembic check` reports no
  drift between the models and the migration.
