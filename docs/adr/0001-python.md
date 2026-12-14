# ADR 0001: Python for the whole system

- Status: accepted (Phase 0) · Spec: D1

## Context
SafeRun has an HTTP API, a worker that drives Docker, an MCP server and a demo
agent. The code users submit is Python too.

## Options considered
- **Python**: first-class SDKs for Docker, FastAPI, MCP and every LLM provider.
- **Go**: excellent for infrastructure (Docker itself is Go), faster, single binary.
- **Node.js**: good async I/O, weaker Docker and data tooling.

## Decision
Python 3.12 for every component.

## Consequences
- One language to learn while learning many infrastructure ideas at once.
- AI-engineering job descriptions ask for Python, so the project maps to them.
- The Docker SDK is synchronous, so the async services call it from a thread pool
  (`anyio.to_thread`) instead of blocking the event loop.
- Raw throughput is lower than Go, but sandbox start-up (hundreds of ms) dominates
  latency, not Python overhead.
