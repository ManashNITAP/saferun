# ADR 0002: FastAPI for the HTTP API

- Status: accepted (Phase 2) · Spec: D2

## Context
The API validates requests, authenticates keys, waits for runs (`wait=true`) and
streams output over WebSockets. Many requests spend most of their time *waiting*.

## Options considered
- Flask: synchronous first; each waiting request would hold a thread.
- Django: brings an ORM, admin and templates we do not need.
- Express (Node): would add a second language.
- **FastAPI**: async-native, Pydantic validation, OpenAPI docs generated from types.

## Decision
FastAPI + Pydantic v2 + Uvicorn.

## Consequences
- Thousands of waiting requests cost a few coroutines, not threads.
- Request models (`schemas/runs.py`) are the validation rules *and* the docs at `/docs`.
- FastAPI returns 422 for validation errors by default; we convert them to 400 in
  the SafeRun error format and strip the `input` field so huge bodies are never
  echoed back.
