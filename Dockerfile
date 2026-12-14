# Image for SafeRun's own trusted components: API, worker, migrations, test runner.
# (Untrusted code never runs in this image; it runs in images/sandbox-python.)
FROM python:3.12-slim AS base

COPY --from=ghcr.io/astral-sh/uv:0.13.15 /uv /uvx /bin/

ENV UV_PROJECT_ENVIRONMENT=/opt/venv \
    UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    PYTHONUNBUFFERED=1 \
    PATH=/opt/venv/bin:$PATH

WORKDIR /app

# Dependencies first, in their own layer, so code edits do not reinstall them.
COPY pyproject.toml uv.lock README.md ./
RUN uv sync --frozen --no-install-project --no-dev --extra mcp

COPY src ./src
COPY migrations ./migrations
COPY alembic.ini ./
COPY mcp_server ./mcp_server
COPY agent_demo ./agent_demo
RUN uv sync --frozen --no-dev --extra mcp

# Non-root user for the API and worker. The blob dirs are created here so the named
# volume inherits this ownership the first time it is mounted.
RUN useradd --uid 10001 --create-home saferun \
    && mkdir -p /data/blobs/runs && chown -R saferun:saferun /data

USER saferun
EXPOSE 8000

# ---------------------------------------------------------------------------
# Test runner: adds dev + load-test dependencies. Source is bind-mounted at /app
# by docker-compose so tests can be edited without rebuilding.
FROM base AS dev
USER root
RUN uv sync --frozen --extra mcp --all-groups
