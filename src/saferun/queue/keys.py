"""Every Redis key name SafeRun uses, in one place."""

from __future__ import annotations

import uuid

RUNS_STREAM = "saferun:runs"  # the job queue (a Redis Stream)
GROUP = "workers"  # its consumer group
REAPER_LOCK = "saferun:reaper"
ALLOWLIST_SEMAPHORE = "saferun:allowlist:slots"


def run_log(run_id: uuid.UUID | str) -> str:
    """Live output of one run (a Redis Stream, replayable)."""
    return f"run:{run_id}:log"


def worker_heartbeat(worker_id: str) -> str:
    return f"saferun:worker:{worker_id}"


def active_runs(api_key_id: uuid.UUID | str) -> str:
    """Set of run ids currently queued or running for an API key."""
    return f"saferun:active:{api_key_id}"


def rate_bucket(api_key_id: uuid.UUID | str) -> str:
    return f"saferun:rate:{api_key_id}"


def cancel_flag(run_id: uuid.UUID | str) -> str:
    return f"saferun:cancel:{run_id}"


def session_lock(session_id: uuid.UUID | str) -> str:
    return f"saferun:session:{session_id}:lock"
