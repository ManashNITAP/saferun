# ADR 0023: Prometheus (pull) + a provisioned Grafana dashboard

- Status: accepted (Phase 7) · Spec: D23

## Context
We need to see what the service is doing: how many runs succeed or fail, how long
sandboxes take to start (warm vs cold), how long runs wait in the queue, and how
full the pool is. The numbers also become the results in the README, so they must
come from the running system, not from guesses.

## Options
1. Push metrics to a hosted service (Datadog, Grafana Cloud): costs money, needs an
   account and a secret key, and sends data off the machine.
2. Logs only: we already log every run in JSON, but computing a p95 from logs means
   re-reading all of them for every question.
3. **Prometheus pull model + Grafana**: each process keeps counters and histograms
   in memory and serves them on `/metrics`; Prometheus fetches ("scrapes") them every
   5 s and stores time series; Grafana draws them.

## Decision
Option 3, as SPEC D23 says.
- The API serves `/metrics` on its own port (8000). Each worker serves its registry
  on port 9101 from a small thread (`prometheus_client.start_http_server`), so
  scraping keeps working while the event loop is busy.
- Prometheus finds workers with `dns_sd_configs` on the compose service name
  `worker`: Docker's DNS returns one address per replica, so scaling the workers
  needs no config change.
- Durations are **histograms** with buckets chosen for this system (5 ms to 21 s for
  sandbox start). Grafana computes p50/p95 with `histogram_quantile` over all
  workers. Summaries were rejected because their quantiles cannot be combined
  across processes.
- Labels have a small fixed set of values (status, runtime, start kind, network,
  reason, kind); never a run id or key, so the number of series stays bounded.
- Prometheus and Grafana are in the `observability` compose profile, bound to
  `127.0.0.1`, with the dashboard provisioned from
  `deploy/grafana/dashboards/saferun.json` (read-only in the UI). Anonymous users
  get the Viewer role so the dashboard opens without a login; editing needs the
  admin password from `.env`.

## Consequences
- The core stack stays small; `docker compose --profile observability up -d` adds
  monitoring when wanted.
- `/metrics` has no auth (like `/healthz`). Its labels hold no secrets, and the port
  is bound to localhost. If the API is ever exposed, put `/metrics` behind a
  firewall or a token (THREAT_MODEL.md).
- Histogram percentiles are estimates (interpolated inside a bucket). Exact numbers
  for the README come from `scripts/bench.py`, which measures each request.
- Counters reset when a process restarts; `rate()` and `increase()` handle that.
