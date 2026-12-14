# ADR 0033: gVisor cannot be verified on Docker Desktop

- Status: accepted (Phase 6) · New decision while building

## Context
SPEC Phase 6 asks to install `runsc` (gVisor), run the full test and attack suite
on it, and benchmark runc against runsc. This project was built on Windows 11 with
Docker Desktop 29.9.2. Docker Desktop runs the engine in a managed WSL2 VM: we
checked `docker info`, and the runtimes are `runc`, `nvidia` and
`io.containerd.runc.v2`. Adding `runsc` means placing the binary inside that VM and
editing its `daemon.json`, which Docker Desktop does not support and may undo on
update. SPEC 1.2 also says system-level installs are the user's call, not ours.

## Options
1. Hack `runsc` into the Docker Desktop VM: unsupported, fragile, and a result from
   it would not say much about a real server.
2. **Build and wire everything for `runsc`, verify on `runc` here, and give exact
   install steps** for Ubuntu in WSL2 (Docker Engine instead of Docker Desktop) or
   a Linux VM. Run the gVisor job where it works out of the box: GitHub's Ubuntu
   runners in CI.
3. Drop gVisor: loses the strongest isolation option in the threat model.

## Decision
Option 2 (the user chose "build all, verify on runc").
- `SAFERUN_RUNTIME=runsc` is a supported setting; the driver passes
  `runtime="runsc"`, and the code paths that differ (OOM evidence from cgroup
  files, `/proc` contents) handle a missing value instead of guessing.
- Tests that only make sense on gVisor are marked `runsc` and **skipped** (not
  passed) here; the skip reason says why.
- `docs/BENCHMARKS.md` shows runc numbers from real runs on this machine and
  **"not measured"** for runsc. No number is estimated or copied from elsewhere.
- `docs/SETUP.md` section 3 has the exact commands for the user to run
  (Docker Engine + `runsc install` in Ubuntu on WSL2).

## Consequences
- Isolation on this machine is container isolation (namespaces, cgroups, seccomp,
  dropped capabilities, read-only root, no network): strong against the attack
  suite, but a kernel bug is shared with the host. The threat model says so.
- The gVisor claims in this repo are limited to what the CI job shows on GitHub's
  runners: the integration, attack and chaos suites pass on `runsc` (87 tests, runs
  49317260686 and 49319758863, after the fixes in ADR 0037), and the runc vs runsc
  benchmark in `docs/BENCHMARKS.md`. Nobody has run SafeRun on a gVisor production
  host.
