# ADR 0019: Layered container hardening

- Status: accepted (Phase 1) · Spec: D19

## Context
No single control stops every attack. A bug or misconfiguration in one should not
be enough to escape.

## Decision
Every sandbox is created with all of these (code: `DockerRuntime._container_kwargs`,
verified by `tests/integration/test_driver.py::test_hardening_settings_applied`):

| Control | Setting | Blocks |
|---|---|---|
| Non-root user | `user=65534:65534` | root-only files, root-only syscalls |
| Read-only root | `read_only=True` | tampering with Python, libraries, `/etc` |
| tmpfs work areas | `/workspace` 128 MB, `/tmp` 64 MB `noexec` | disk filling the host; runs leave nothing behind |
| Memory | `mem_limit = memswap_limit` | memory bombs (no swap thrash) |
| CPU | `nano_cpus` | one run starving others |
| Processes | `pids_limit=64` | fork bombs |
| ulimits | `nofile=256`, `fsize=50MB`, `core=0` | fd exhaustion, one huge file, core dumps |
| Capabilities | `cap_drop=ALL` | root-like powers (`CAP_NET_RAW`, `CAP_SYS_ADMIN`, ...) |
| `no-new-privileges` | `security_opt` | gaining privileges via setuid binaries |
| seccomp | Docker default profile | dangerous syscalls (`mount`, `kexec`, `bpf`, ...) |
| Network | `network_mode=none` | exfiltration, metadata endpoints |
| IPC | `ipc_mode=private` | shared memory with other containers |
| No mounts | no binds, never the Docker socket | host filesystem access |
| Clean env | only 5 harmless variables | leaking secrets |
| `init=True` | tini as PID 1 | zombie processes |
| `hostname=sandbox` | | leaking host names |

Plus, in the image: setuid/setgid bits stripped from every binary.

## Consequences
- Attack tests 1-10 and 18-19 pass at driver level (Phase 1) on runc.
- We do not set an `nproc` ulimit: it counts per UID host-wide, and all sandboxes
  share UID 65534, so they would interfere; `pids_limit` is per-container.
