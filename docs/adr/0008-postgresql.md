# ADR 0008: PostgreSQL as the database

- Status: accepted (Phase 2) · Spec: D8

## Context
We store API keys, runs (with code, output and timings), sessions and file
metadata. Several processes (API replicas, workers) write at the same time.

## Options considered
- SQLite: one writer at a time; poor fit for many processes.
- MongoDB: no benefit for clearly relational data.
- **PostgreSQL**: constraints, transactions, row-level locking, enums.

## Decision
PostgreSQL 16 with SQLAlchemy 2 (async, asyncpg) and Alembic migrations.

## Consequences
- `UNIQUE (api_key_id, idempotency_key)` makes idempotency race-free: if two
  identical requests arrive together, the database rejects the second insert and
  the API returns the first run.
- Conditional updates (`UPDATE ... WHERE status='queued' RETURNING`) give atomic
  state transitions without explicit locks (ADR 0009).
- Timings are computed with the database clock (`now() - created_at`) so all
  components share one clock.
- TEXT columns cannot hold NUL bytes: output is sanitised before storage.
