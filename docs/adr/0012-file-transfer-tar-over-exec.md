# ADR 0012: File transfer by streaming a tar archive over exec stdin

- Status: accepted, spike passed on runc (Phase 1); runsc not yet verified · Spec: D12

## Context
Sandboxes have a read-only root filesystem and an in-memory `tmpfs` at
`/workspace`. We must copy `main.py` and input files in, and results out.

## Options considered
- Docker `put_archive` / `get_archive`: known to be unreliable with tmpfs mounts
  and read-only roots.
- Bind-mount a host folder: breaks when the worker itself runs in a container
  (host and container paths differ) and opens a channel to the host filesystem.
- Base64 in command arguments: Linux caps one argument at 128 KiB.
- **Run `tar -x -C /workspace -f -` inside the sandbox and stream the archive
  into its stdin.**

## Decision
Inputs: build the tar in memory on the worker, `exec_create(stdin=True)`,
`exec_start(socket=True)`, `sendall()` the bytes, then `shutdown(SHUT_WR)`
(half-close: "no more input, but I am still listening"), read until EOF and check
the exit code. Outputs: `tar -c -C /workspace -f - out` streamed back with a size
cap, then read safely (ADR 0022).

Fallback (as the spec requires): chunked base64. A constant shell script
`printf %s "$1" | base64 -d >> file` gets each 64 KiB chunk as a separate
argument (never pasted into the script), then `tar -x` unpacks the staged file.

## Spike result (tests/integration/test_spike_upload.py)
Measured on Docker Desktop 29.9.2 (WSL2), runc, worker in a Linux container:

| Mode | 3 MB upload (random bytes, + small file) |
|---|---|
| tar over stdin | 128 ms |
| chunked base64 | 3,002 ms |

Both modes put byte-identical files (SHA-256 checked) into the tmpfs, owned by
uid 65534. The runsc case is written and skips with a reason when `runsc` is not
registered (it was not on this machine, ADR 0033).

**Finding:** on Windows the Docker SDK uses a named pipe whose `shutdown()` closes
the whole connection, so half-close is impossible there. The driver detects the
named pipe and uses the base64 fallback; the worker runs in a Linux container
and always gets the fast path (ADR 0027).

## Consequences
- Works with tmpfs and read-only roots and on any runtime that supports exec.
- `exec_start(socket=True)` exposes a semi-private `_sock` attribute; this is
  wrapped in one helper (`DockerRuntime._upload_stdin_sync`) with comments.
- Archiving `out` *from its parent* means a user who replaces `out/` with a
  symlink gets the symlink archived (and rejected), not the target directory.
