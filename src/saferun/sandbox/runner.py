"""Run user code inside an existing sandbox: upload, execute, classify, collect.

This is the part of SPEC 8.8 that does not care where the sandbox came from (warm
pool, cold start, session) or where results go (database, CLI). The worker and
``saferun-cli`` both call it.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field

from saferun.limits import (
    MAIN_FILE,
    OUT_DIR,
    OUTPUT_FILES_MAX_BYTES,
    OUTPUT_FILES_MAX_COUNT,
    OUTPUT_MAX_BYTES,
    WATCHDOG_GRACE_S,
    WORKSPACE_DIR,
)
from saferun.sandbox.classify import RunStatus, classify
from saferun.sandbox.runtime import ChunkCallback, SandboxExit, SandboxHandle, SandboxRuntime

# `docker exec` reports 128 when it loses the process without an exit status, which
# is what happens when the whole sandbox stops underneath it.
EXEC_LOST = 128
DIED_WAIT_S = 3.0


@dataclass
class RunOutcome:
    """Everything a caller needs to record about one execution."""

    status: RunStatus
    error_reason: str | None
    exit_code: int | None
    stdout: str
    stderr: str
    truncated: bool
    exec_ms: int
    files: dict[str, bytes] = field(default_factory=dict)
    sandbox_destroyed: bool = False  # we destroyed it to stop the run
    sandbox_died: bool = False  # it stopped on its own (see SandboxExit)

    @property
    def sandbox_gone(self) -> bool:
        """The sandbox cannot be used again (matters for sessions)."""
        return self.sandbox_destroyed or self.sandbox_died


def to_text(data: bytes) -> str:
    """Decode untrusted output for storage.

    Invalid UTF-8 becomes U+FFFD, and NUL characters are replaced too because
    PostgreSQL TEXT columns cannot store them.
    """
    return data.decode("utf-8", errors="replace").replace("\x00", "�")


def build_command(timeout_s: int) -> list[str]:
    """The exact command run for user code (inner timeout layer, ADR 0013)."""
    return ["timeout", "-s", "KILL", f"{timeout_s}s", "python", f"{WORKSPACE_DIR}/{MAIN_FILE}"]


async def run_code(
    runtime: SandboxRuntime,
    h: SandboxHandle,
    *,
    code: str,
    files: dict[str, bytes],
    timeout_s: int,
    on_chunk: ChunkCallback | None = None,
    cancel: asyncio.Event | None = None,
    oom_baseline: int | None = 0,
    max_output_bytes: int = OUTPUT_MAX_BYTES,
) -> RunOutcome:
    """Upload ``code`` as main.py plus ``files``, run it, and collect results.

    ``oom_baseline`` is the sandbox's OOM-kill counter before this run (0 for a
    fresh sandbox; sessions read it first). None disables the cgroup evidence.
    """
    await runtime.put_files(h, {MAIN_FILE: code.encode("utf-8"), **files})
    result = await runtime.exec(
        h,
        build_command(timeout_s),
        timeout_s=timeout_s + WATCHDOG_GRACE_S,
        max_output_bytes=max_output_bytes,
        on_chunk=on_chunk,
        cancel=cancel,
    )

    # Did the sandbox itself stop? Under runc an OOM kills one process and the
    # container lives on; under gVisor it (and a fork bomb) takes the whole sandbox
    # down. Only abnormal endings are checked; a lost exec waits for Docker to see it.
    died: SandboxExit | None = None
    if result.exit_code != 0 and result.killed_reason is None and not result.sandbox_destroyed:
        lost = result.exit_code is None or result.exit_code == EXEC_LOST
        died = await runtime.exit_state(h, wait_s=DIED_WAIT_S if lost else 0.0)

    notes: list[str] = []
    if died is not None:
        status: RunStatus = "killed"
        reason: str | None = "oom_killed" if died.oom_killed else "sandbox_died"
        notes.append(
            "[saferun] the sandbox stopped during the run: "
            + ("out of memory" if died.oom_killed else f"it exited ({died.exit_code})")
        )
    else:
        oom_killed: bool | None = None
        evidence = oom_baseline is not None and not result.sandbox_destroyed
        if result.exit_code in (124, 137) and evidence:
            count = await runtime.oom_kill_count(h)
            oom_killed = None if count is None or oom_baseline is None else count > oom_baseline
        status, reason = classify(result, timeout_s, oom_killed)

    out_files: dict[str, bytes] = {}
    if not result.sandbox_destroyed and died is None and status != "cancelled":
        collected = await runtime.get_files(
            h, OUT_DIR, OUTPUT_FILES_MAX_BYTES, OUTPUT_FILES_MAX_COUNT
        )
        out_files = collected.files
        notes += [f"[saferun] rejected output entry {r}" for r in collected.rejected]
        if collected.over_limit:
            notes.append(
                f"[saferun] output files exceed the limit ({OUTPUT_FILES_MAX_COUNT} files / "
                f"{OUTPUT_FILES_MAX_BYTES // (1024 * 1024)} MB); extra files were not collected"
            )
    if result.truncated:
        notes.append(f"[saferun] output exceeded {max_output_bytes} bytes; run was stopped")

    stderr = to_text(result.stderr)
    if notes:
        stderr = stderr + ("\n" if stderr and not stderr.endswith("\n") else "") + "\n".join(notes)
    return RunOutcome(
        status=status,
        error_reason=reason,
        exit_code=result.exit_code,
        stdout=to_text(result.stdout),
        stderr=stderr,
        truncated=result.truncated,
        exec_ms=result.duration_ms,
        files=out_files,
        sandbox_destroyed=result.sandbox_destroyed,
        sandbox_died=died is not None,
    )
