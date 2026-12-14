# ADR 0016: Live output through a Redis Stream per run

- Status: accepted (Phase 3) · Spec: D16

## Context
Clients (agents, the WebSocket endpoint, `wait=true`) want output while a run is
going, and a client may connect after the run has started, or even after it ended.

## Options
- Redis Pub/Sub: fire-and-forget. A late subscriber misses everything before it.
- Clients poll `GET /v1/runs/{id}`: adds latency and database load, and output only
  appears when the run ends.
- **A Redis Stream per run, `run:{id}:log`.**

## Decision
The worker appends `{type: stdout|stderr, data}` entries as output arrives
(`MAXLEN ~ 5000`), then a final `{type: end, status, exit_code}` and an expiry of
`RUN_LOG_TTL_SECONDS` (1 h). The WebSocket handler replays with `XREAD` from `0-0`
and keeps following with `XREAD BLOCK 2000` until `end`. `wait=true` blocks on the
same stream instead of polling Postgres.

Bytes are decoded with an *incremental* UTF-8 decoder per stream
(`errors="replace"`), so a multi-byte character split across two chunks is not
mangled, and invalid bytes become U+FFFD.

## Consequences
- A late client gets the full output (the integration test connects after the
  run ended and receives every line plus `end`).
- If the log has expired, the WebSocket falls back to the stored stdout/stderr in
  Postgres.
- An open log gets a 1 h safety TTL on its first write, so a run whose `end` was
  never written (crash with no recovery) cannot leave a stream in Redis forever.
- Memory is bounded per run by `MAXLEN` and by the 1 MiB output cap of the run.
