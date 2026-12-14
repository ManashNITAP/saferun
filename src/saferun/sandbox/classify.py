"""Turn the raw outcome of an exec into a run status (SPEC 8.8 step 6).

Kept as a pure function (no Docker, no I/O) so every rule is unit tested.

Exit code 137 means "killed by SIGKILL" (128 + 9). Two very different things send
SIGKILL: our inner ``timeout -s KILL`` when time runs out, and the kernel's OOM
killer when the memory limit is hit. We tell them apart in two ways:

1. **Evidence** (preferred, ADR 0028): the container's cgroup counter
   ``memory.events: oom_kill`` went up during the run -> it was the OOM killer.
2. **Heuristic** (fallback when that counter is unavailable): if the process ran
   for (about) the full timeout, ``timeout`` killed it; if it died earlier, it was
   *probably* the OOM killer, so we say ``likely_oom``. It is a heuristic because
   user code can also kill itself with SIGKILL or call ``sys.exit(137)``.
"""

from __future__ import annotations

from typing import Literal

from saferun.sandbox.runtime import ExecResult

RunStatus = Literal[
    "queued", "running", "succeeded", "failed", "timed_out", "killed", "error", "cancelled"
]
TERMINAL_STATUSES: frozenset[str] = frozenset(
    {"succeeded", "failed", "timed_out", "killed", "error", "cancelled"}
)
# Our elapsed time includes exec start-up, so a timeout kill always measures a
# little *over* timeout_s. The tolerance only absorbs clock jitter.
TIMEOUT_TOLERANCE_MS = 250


def classify(
    result: ExecResult, timeout_s: int, oom_killed: bool | None
) -> tuple[RunStatus, str | None]:
    """Return ``(status, error_reason)`` for a finished exec.

    ``oom_killed`` is True/False when cgroup evidence was available, else None.
    """
    if result.killed_reason == "output_limit":
        return "killed", "output_limit"
    if result.killed_reason == "watchdog":
        return "timed_out", "watchdog"
    if result.killed_reason == "cancelled":
        return "cancelled", None

    code = result.exit_code
    if code is None:
        return "error", "exit_code_unknown"
    if code == 0:
        return "succeeded", None
    if code in (124, 137):
        if oom_killed:
            return "killed", "oom_killed"
        ran_full_time = result.duration_ms >= timeout_s * 1000 - TIMEOUT_TOLERANCE_MS
        if code == 124 or ran_full_time:
            return "timed_out", None
        if oom_killed is None:
            return "killed", "likely_oom"
        # cgroup says no OOM and time was not up: the code killed itself.
    return "failed", None
