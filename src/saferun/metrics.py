"""Prometheus metrics (SPEC 8.15). Each process (API, every worker) has its own
registry and its own ``/metrics`` endpoint; Prometheus scrapes them all.

Names follow Prometheus conventions: ``_total`` for counters, ``_seconds`` for
durations, base units only. Labels have a small, fixed set of values (never a
run id or an API key), so the number of time series stays bounded.
"""

from __future__ import annotations

from prometheus_client import Counter, Gauge, Histogram

# Container start on Docker Desktop is seconds; a warm acquire is milliseconds.
_START_BUCKETS = (0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1, 2, 3, 5, 8, 13, 21)
_RUN_BUCKETS = (0.1, 0.25, 0.5, 1, 2, 3, 5, 8, 13, 21, 34, 55, 89)
_WAIT_BUCKETS = (0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1, 2, 5, 10, 30, 60, 120)

RUNS_TOTAL = Counter(
    "saferun_runs_total",
    "Runs that reached a final status.",
    ["status", "runtime", "start_kind", "network"],
)
RUN_DURATION = Histogram(
    "saferun_run_duration_seconds",
    "Run duration from claim to final status (sandbox start + exec + output).",
    ["runtime", "start_kind"],
    buckets=_RUN_BUCKETS,
)
SANDBOX_START = Histogram(
    "saferun_sandbox_start_seconds",
    "Time to get a ready sandbox: pool acquire (warm) or create (cold).",
    ["runtime", "kind"],
    buckets=_START_BUCKETS,
)
QUEUE_WAIT = Histogram(
    "saferun_queue_wait_seconds",
    "Time from run creation to a worker claiming it.",
    buckets=_WAIT_BUCKETS,
)
ACTIVE_SANDBOXES = Gauge(
    "saferun_active_sandboxes", "Sandboxes currently executing a run in this worker."
)
POOL_SIZE = Gauge("saferun_pool_size", "Idle warm sandboxes in this worker's pool.")
POOL_HITS = Counter("saferun_pool_hits_total", "Runs that got a warm sandbox from the pool.")
POOL_MISSES = Counter(
    "saferun_pool_misses_total", "Default-profile runs that found the pool empty (cold start)."
)
OUTPUT_TRUNCATED = Counter("saferun_output_truncated_total", "Runs whose output hit the size cap.")
RATE_LIMITED = Counter(
    "saferun_rate_limited_total",
    "Requests rejected with 429.",
    ["reason"],  # rate | concurrency | sessions
)
REAPER_CLEANED = Counter(
    "saferun_reaper_cleaned_total",
    "Things the reaper removed.",
    ["kind"],  # container | session | network | slot | consumer
)
