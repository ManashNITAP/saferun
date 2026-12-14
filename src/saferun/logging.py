"""Structured (JSON) logging with structlog.

Why JSON logs: every line becomes a small record (``{"event": ..., "run_id": ...}``)
that log tools can filter by field. ``bind_contextvars(run_id=...)`` attaches the
run id to every log line produced while that run is being handled, so one run can
be followed across the API and the worker.

Rule (SPEC 8.15): never log code, file contents or full API keys.
"""

from __future__ import annotations

import logging
import sys

import structlog


def configure_logging(level: str = "INFO", json: bool = True) -> None:
    """Configure stdlib logging and structlog once per process."""
    log_level = getattr(logging, level.upper(), logging.INFO)
    logging.basicConfig(format="%(message)s", stream=sys.stdout, level=log_level)
    # The docker SDK and urllib3 are chatty at INFO; keep them quiet.
    for noisy in ("urllib3", "docker", "asyncio"):
        logging.getLogger(noisy).setLevel(logging.WARNING)

    renderer: structlog.typing.Processor = (
        structlog.processors.JSONRenderer() if json else structlog.dev.ConsoleRenderer()
    )
    structlog.configure(
        processors=[
            structlog.contextvars.merge_contextvars,
            structlog.processors.add_log_level,
            structlog.processors.TimeStamper(fmt="iso", utc=True),
            structlog.processors.StackInfoRenderer(),
            structlog.processors.format_exc_info,
            renderer,
        ],
        wrapper_class=structlog.make_filtering_bound_logger(log_level),
        logger_factory=structlog.PrintLoggerFactory(file=sys.stdout),
        cache_logger_on_first_use=True,
    )


def get_logger(name: str | None = None) -> structlog.typing.FilteringBoundLogger:
    """Return a structlog logger (``name`` is recorded as ``logger_name``).

    Passing the name as an initial value keeps the logger *lazy*: it picks up the
    configuration at first use, so module-level loggers created at import time
    still log JSON once ``configure_logging`` has run.
    """
    logger: structlog.typing.FilteringBoundLogger = (
        structlog.get_logger(logger_name=name) if name else structlog.get_logger()
    )
    return logger
