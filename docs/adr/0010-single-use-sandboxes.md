# ADR 0010: Single-use sandboxes (destroy after every one-shot run)

- Status: accepted (Phase 1) · Spec: D10

## Context
Creating a container costs time (on the Docker Desktop machine used here, about
2.5 s to start and about 2 s to remove, measured with plain `docker run` /
`docker rm -f`). Reusing a container after "cleaning" it would be faster.

## Options considered
- Reuse sandboxes after deleting files and killing processes.
- **Destroy after each run; get speed from a warm pool of never-used sandboxes.**

## Decision
One-shot runs always get a sandbox no one has used before, and it is destroyed
afterwards. Sessions are the explicit exception (the user asks for state).

## Consequences
- No data can leak between runs or tenants through leftover files, `/tmp`,
  background processes or changed environment, because nothing is left over.
- Cleaning logic (error-prone) does not exist.
- Start-up cost is hidden by the warm pool (ADR 0011). Removal happens *after*
  results are saved, so its cost is off the request's critical path.
