# ADR 0020: The worker never executes user code

- Status: accepted (Phase 1) · Spec: D20

## Context
It is tempting to run tiny snippets with `exec()` or `subprocess` in the worker to
skip container start-up.

## Decision
Never. User code runs only inside sandboxes. The worker only *builds argument
lists* for `docker exec` (no shell strings with user input) and *reads* untrusted
data (output, tar archives) with size caps.

## Consequences
- The worker holds the Docker socket (root-equivalent) and database credentials;
  running untrusted code there would hand both to an attacker.
- Speed comes from the warm pool instead.
- Code review rule: `grep` for `eval(`, `exec(`, `shell=True` and `os.system` in
  `src/` must find nothing that touches user input.
