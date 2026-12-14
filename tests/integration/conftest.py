"""Fixtures for tests that drive a real Docker engine (no mocks, ADR 0024)."""

from __future__ import annotations

import os
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator
from typing import Any

import docker
import pytest

from saferun.sandbox import default_spec
from saferun.sandbox.docker_runtime import DockerRuntime
from saferun.sandbox.runner import RunOutcome, run_code
from saferun.sandbox.runtime import RuntimeName, SandboxHandle
from tests.conftest import assert_no_leaked_sandboxes

RUNTIME: RuntimeName = "runsc" if os.environ.get("SAFERUN_RUNTIME") == "runsc" else "runc"
IMAGE = os.environ.get("SAFERUN_SANDBOX_IMAGE", "saferun/sandbox-python:latest")
TEST_LABELS = {"saferun.kind": "test"}

RunPy = Callable[..., Awaitable[RunOutcome]]


@pytest.fixture(scope="session")
def docker_client() -> docker.DockerClient:
    try:
        client = docker.from_env(version="auto")
        client.ping()
    except docker.errors.DockerException as exc:  # a real failure, not a skip
        pytest.fail(f"Docker is not reachable: {exc}")
    return client


@pytest.fixture(scope="session", autouse=True)
def no_leftover_test_sandboxes(docker_client: docker.DockerClient) -> Iterator[None]:
    """After the whole session, no sandbox created by these tests may remain."""
    yield
    left = docker_client.containers.list(
        all=True, filters={"label": ["saferun=1", "saferun.kind=test"]}
    )
    for c in left:
        c.remove(force=True)
    assert not left, f"leftover sandboxes: {[c.id[:12] for c in left]}"
    assert_no_leaked_sandboxes(docker_client)


def runtime_available(client: docker.DockerClient, name: str) -> bool:
    return name in (client.info().get("Runtimes") or {})


@pytest.fixture
def runtime(docker_client: docker.DockerClient) -> DockerRuntime:
    return DockerRuntime(RUNTIME, client=docker_client)


@pytest.fixture
async def sandbox(runtime: DockerRuntime) -> AsyncIterator[SandboxHandle]:
    h = await runtime.create(default_spec(runtime.name, IMAGE, labels=TEST_LABELS))
    yield h
    await runtime.destroy(h)


@pytest.fixture
def run_py(runtime: DockerRuntime) -> RunPy:
    """Run code in a fresh single-use sandbox, like a one-shot run."""

    async def _run(
        code: str,
        *,
        timeout_s: int = 10,
        files: dict[str, bytes] | None = None,
        **spec_kwargs: Any,
    ) -> RunOutcome:
        h = await runtime.create(
            default_spec(runtime.name, IMAGE, labels=TEST_LABELS, **spec_kwargs)
        )
        try:
            return await run_code(runtime, h, code=code, files=files or {}, timeout_s=timeout_s)
        finally:
            await runtime.destroy(h)

    return _run
