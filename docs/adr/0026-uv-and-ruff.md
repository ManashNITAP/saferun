# ADR 0026: `uv` and `ruff`

- Status: accepted (Phase 0) · Spec: D26

## Context
We need a reproducible Python environment (same versions on every machine, in
Docker and in CI) and fast linting/formatting.

## Options considered
- pip + venv + requirements.txt: familiar, but no real lockfile of the full tree.
- Poetry: lockfile, slower, its own build system conventions.
- **uv**: very fast, standard `pyproject.toml`, `uv.lock` pins every transitive package.
- black + flake8 + isort vs **ruff** (one tool that does all three, much faster).

## Decision
`uv` with a committed `uv.lock`; `ruff` for lint + format; `mypy` for types.

## Consequences
- `uv sync --frozen` in the Dockerfile and CI installs exactly what was tested.
- Dependency groups keep heavy tools out of production images: `dev` (pytest,
  ruff, mypy), `load` (Locust), extra `mcp` (MCP SDK).
- On Windows without `uv` on PATH, call it as `py -3.12 -m uv`.
