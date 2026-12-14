# ADR 0013: Two layers of timeout

- Status: accepted (Phase 1) · Spec: D13

## Context
A run must stop at `timeout_s`, even if user code ignores signals, forks, or a
Docker stream hangs.

## Options considered
- Only an inner `timeout` in the sandbox: precise, but if the exec stream or the
  runtime gets stuck, the worker waits forever.
- Only an outer worker timer: works, but kills the whole sandbox even in normal
  cases and loses the precise exit status.
- **Both.**

## Decision
1. Inner: the command is `timeout -s KILL <N>s python /workspace/main.py`.
   GNU `timeout` puts itself in its own process group and, without
   `--foreground`, sends the signal to the whole group: the script *and* its
   children die. Exit status 137 (128 + SIGKILL).
2. Outer: the driver's read loop has a deadline of `timeout_s + 5 s`
   (`WATCHDOG_GRACE_S`). If it passes, the sandbox is destroyed and the run is
   `timed_out` with `error_reason='watchdog'`.

## Consequences
- Normal timeouts are precise (measured: a 3 s CPU spin ends at about 3 s).
- Exit 137 is ambiguous (timeout vs OOM killer); see ADR 0028.
- A related case found while testing: a background child that inherits stdout
  keeps Docker's output stream open after `main.py` ends. The driver polls the
  exec state and stops reading 0.5 s after the main process exits, so such runs
  finish on time instead of hitting the watchdog.
