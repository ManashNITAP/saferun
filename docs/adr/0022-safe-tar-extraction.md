# ADR 0022: Safe tar extraction

- Status: accepted (Phase 1) · Spec: D22

## Context
The archive of `/workspace/out` is produced by a sandbox that ran untrusted code.
A malicious archive can contain `../../etc/cron.d/x`, absolute paths, symlinks to
`/etc/passwd`, hard links, device files or FIFOs. Extracting it naively on the
worker could write anywhere on the worker host ("path traversal" / "zip slip").

## Decision
`saferun.sandbox.files.read_output_tar`:
1. The raw stream is size-capped while it is read (we never buffer an unbounded stream).
2. For each member: run Python 3.12's `tarfile.data_filter` (rejects absolute
   paths, `..` escapes, links pointing outside, device files), then accept only
   **regular files**, then run our own `validate_relative_path`.
3. Enforce max files (20) and max total bytes (20 MB).
4. Read accepted files **into memory**. Nothing is ever written to the worker's
   disk under a name taken from the archive; blobs get generated keys.
Refused entries are reported to the user in stderr (`[saferun] rejected output entry ...`).

## Consequences
- Symlinks (even harmless inner ones) are not returned; users must write real files.
- Unit tests build malicious archives directly; an integration test creates
  symlinks, a FIFO and a file with a newline in its name from inside a sandbox.
