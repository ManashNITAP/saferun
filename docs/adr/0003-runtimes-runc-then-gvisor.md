# ADR 0003: Containers (runc) first, then gVisor; Firecracker as a stretch

- Status: accepted (Phase 1) · Spec: D3

## Context
We need isolation strong enough for hostile code, but we also need to ship and to
learn. Options differ a lot in strength, speed and setup effort.

## Options considered
| Option | Isolation | Start-up | Effort |
|---|---|---|---|
| **Docker + runc** | namespaces + cgroups; shares the host kernel | fast | low |
| **Docker + gVisor (runsc)** | user-space kernel intercepts syscalls | a bit slower | config change |
| Firecracker microVM | own kernel per sandbox (KVM) | fast-ish | high (needs KVM, rootfs, networking) |
| nsjail / bubblewrap | namespaces + seccomp, no daemon | fast | medium, less transferable |
| WebAssembly (Pyodide) | strong | slow-ish | cannot run arbitrary native packages |

## Decision
Build on Docker with runc first, keep everything behind `SandboxRuntime` (ADR 0004)
so `runsc` is a setting (`SAFERUN_RUNTIME=runsc`), and leave Firecracker as a stretch.

## Consequences
- Fast progress, and the hardening settings teach namespaces/cgroups concretely.
- With runc a kernel bug is a possible escape route; that risk is documented in
  the threat model and is the reason gVisor is supported.
- On this project's Windows machine gVisor could not be tested (ADR 0033).
