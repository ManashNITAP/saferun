# ADR 0028: Detect OOM kills from cgroup `memory.events`

- Status: accepted (Phase 1) · New decision

## Context
Both our inner `timeout` and the kernel's out-of-memory killer end the process
with SIGKILL, so both look like exit code 137. The spec suggests a timing
heuristic: died before the timeout = "likely OOM". That is a guess: user code can
also SIGKILL itself.

## Options considered
- Timing heuristic only.
- Docker's `State.OOMKilled`: only describes the container's main process
  (`sleep infinity`), not processes started with `exec`.
- **Read the container's cgroup v2 counter `memory.events: oom_kill`.** It counts
  every OOM kill inside the container's cgroup, including exec'd processes.

## Decision
When an exec ends with 137/124 and the sandbox still exists, run
`cat /sys/fs/cgroup/memory.events` inside it (read-only kernel file, cannot be
forged by the sandbox) and compare `oom_kill` with the value before the run (0 for
a fresh sandbox, read first for sessions). Results:
- counter went up -> `killed`, `error_reason='oom_killed'`;
- counter unchanged and time was up -> `timed_out`;
- counter unchanged and time was not up -> `failed` (the code killed itself);
- counter unavailable (e.g. a runtime that does not expose it) -> the spec's
  heuristic: `killed`, `error_reason='likely_oom'`.

## Consequences
- One extra short exec, only for runs that died with SIGKILL.
- Under gVisor the file is missing (it shows a cgroup v1 view without an OOM
  counter), and an OOM stops the whole sandbox rather than one process. The runner
  then reads Docker's `OOMKilled` flag for the stopped container (ADR 0037), so
  the run is still reported as `oom_killed`, not as a guess.
