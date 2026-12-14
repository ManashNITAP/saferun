# ADR 0004: A `SandboxRuntime` interface with swappable drivers

- Status: accepted (Phase 1) · Spec: D4

## Context
The core idea of SafeRun is comparing isolation levels on the same workload. If
Docker calls were spread across the worker, pool and tests, switching or adding a
runtime would mean touching all of them.

## Options considered
- Call the Docker SDK directly wherever needed.
- **A small `typing.Protocol` with the few operations a sandbox needs.**

## Decision
`src/saferun/sandbox/runtime.py` defines `SandboxRuntime` with `create`,
`put_files`, `exec`, `get_files`, `destroy`, plus `is_running` and
`oom_kill_count`. Data classes (`SandboxSpec`, `SandboxHandle`, `ExecResult`,
`CollectedFiles`) carry inputs and outputs. `DockerRuntime` implements it for
`runc` and `runsc`.

## Consequences
- Pool, sessions, runner, worker, CLI, tests and benchmarks are runtime-agnostic.
- A `Protocol` uses structural typing: a Firecracker driver only has to provide
  the same methods, no inheritance needed.
- `get_files` returns `CollectedFiles` (files + rejected entries + over-limit
  flag) instead of a bare dict, because callers must report refused entries.
