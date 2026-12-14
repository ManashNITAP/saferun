# ADR 0037: Handle the ways gVisor behaves differently from runc

- Status: accepted (Phase 9) · New decision while building

## Context
The first CI run of the stack suites on `runsc` (gVisor) failed 12 of 87 tests,
although the same suites pass on `runc`. We ran a diagnostic job on a GitHub
Ubuntu runner (`diag/` scripts, one sandbox per probe) to see what gVisor actually
does instead of guessing. It showed four differences:

| What | runc | gVisor (measured on the runner) |
|---|---|---|
| Name lookup inside a sandbox | Docker's embedded DNS at `127.0.0.11` answers for `saferun-proxy` | `127.0.0.11` refuses the connection; connecting to the proxy's IP works |
| Memory bomb over the limit | the kernel kills the process; the container keeps running | the limit also covers gVisor's own kernel (the "Sentry"), which is killed: the whole sandbox stops, `docker exec` exits 128, Docker reports `OOMKilled=true`, exit code 137 |
| Fork bomb against `pids_limit` | `fork` fails, the container keeps running | the sandbox stops (exit 2 with the default `pids_limit` of 64; an OOM kill with a limit of 1024) |
| Writing to the read-only root | `EROFS` ("Read-only file system") | `EACCES` ("Permission denied"); the root is still mounted `ro` |
| cgroup files | cgroup v2: `/sys/fs/cgroup/memory.max`, `memory.events` | a cgroup v1 view: `/sys/fs/cgroup/memory/memory.limit_in_bytes`, no OOM counter |

None of these is a security gap: each limit still holds. But the worker reported
them as platform errors (`error`), and allowlist runs could not reach the proxy.

## Options
1. Mark the failing tests "runc only". This hides real behaviour, and SPEC 12 says
   tests are never skipped or weakened to make them pass.
2. **Make the worker handle both runtimes, and make each test check the property
   that matters (limit enforced, root read-only) instead of one runtime's error
   text.**

## Decision
Option 2.
- **Proxy by IP.** After connecting the proxy to a run's network, the worker reads
  the proxy's address on that network (`sandbox/network.py`, `RunNetwork`) and
  sets `HTTP(S)_PROXY=http://<ip>:3128` in the sandbox. This works on both
  runtimes; the stack itself still uses the name `saferun-proxy`.
- **A sandbox that stops during a run.** When the code ends with a non-zero exit
  code, the runner asks Docker whether the container is still running. If the exec
  itself was lost (no exit code, or 128), it waits up to 3 seconds
  (`DIED_WAIT_S`) for Docker to notice. If the container has stopped, the run is
  `killed` with `error_reason` `oom_killed` (Docker's `OOMKilled`) or
  `sandbox_died` (any other exit), and a short note explains it in the output.
  Output files are not collected from a stopped container. A session whose
  sandbox stopped is closed with status `error`, like a session whose sandbox was
  destroyed by the output cap or a cancel.
- **Tests check the property, not the message.** The read-only tests first check
  that `/` is mounted `ro` in `/proc/self/mounts`, then accept `EROFS` or
  `EACCES` for each write. The session test reads the memory limit from the v2 or
  the v1 file. The container-id probe looks in `mountinfo` and then in
  `/proc/self/cgroup`.
- **Sessions and OOM.** On runc a session survives an OOM-killed run (the test
  runs two bombs and checks the session still works). On gVisor the same test
  checks that the OOM is reported and that the session is closed: a further run
  gets `409 session_not_active`.

## Consequences
- Allowlist mode no longer depends on DNS inside the sandbox. The proxy's address
  is read from Docker per run, never hard-coded.
- On gVisor an out-of-memory or fork-bomb run costs the whole sandbox. For one-shot
  runs this changes nothing (they are single-use anyway). For sessions the user
  loses the session's files and has to open a new one. The API reports it clearly
  (`killed` + `oom_killed`/`sandbox_died`, session status `error`).
- The runtime-specific paths are covered by unit tests with a fake runtime
  (`tests/unit/test_runner.py`) as well as the CI job on `runsc`.
- Result: in CI runs 49317260686 and 49319758863 the integration, attack and chaos
  suites passed on `runsc` (87 passed, none skipped), on the same GitHub runner
  image that failed 12 of them before. The runc job of the second run passed too
  (85 passed, 2 skipped: the two gVisor-only tests).
