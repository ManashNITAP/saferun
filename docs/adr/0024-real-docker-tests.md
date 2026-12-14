# ADR 0024: Real-Docker integration tests and an attack suite instead of mocks

- Status: accepted (Phase 1) · Spec: D24

## Context
SafeRun's value is *proven* isolation. A mocked Docker client would only prove
that our code calls the mock.

## Decision
- `tests/unit`: pure logic (paths, tar safety, classification, validation, rate
  limiter, queue) and runs in under a second; no Docker.
- `tests/integration`: real containers through the driver, plus full API flows.
- `tests/attacks`: the SPEC 9.3 table through the public API; each test also
  checks that a normal run afterwards still succeeds.
- These suites run in the `tests` compose service (a Linux container with the
  Docker socket) and in CI on Ubuntu runners.
- A session-level fixture fails the run if any test sandbox is left behind.

## Consequences
- Slower (each sandbox costs ~2-5 s on Docker Desktop), so the default `pytest`
  only runs unit tests; integration/attack suites are selected by path.
- Tests that need gVisor skip with an explicit reason when `runsc` is missing;
  that is reported, never hidden.
