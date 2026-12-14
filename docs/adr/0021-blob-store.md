# ADR 0021: Files in a blob-store interface backed by local disk

- Status: accepted (Phase 2) · Spec: D21

## Context
Runs carry input files (up to 10 MB) and produce output files (up to 20 MB).

## Options considered
- Postgres `bytea`: bloats the database, backups and every query that touches runs.
- S3/MinIO from day one: another service to run locally.
- **An interface (`put`, `get`, `stream`, `delete_prefix`) with a local-disk class.**

## Decision
`LocalBlobStore` writes files under `SAFERUN_BLOB_DIR` (a named Docker volume shared
by the API and the workers). Keys are generated (`runs/<run_id>/<in|out>/<uuid4>`)
and validated against a strict pattern; user file names live only in `run_files.path`.

## Consequences
- A malicious file name cannot influence where bytes are written.
- Writes are atomic (write to `.tmp`, then rename).
- The API needs read/write access to the volume but still no Docker access.
- Moving to S3/MinIO = one new class; single-host only until then.
