"""Attack suite fixtures (SPEC 9.3).

Every attack goes through the public API, asserts the expected outcome, and then
asserts the service is still healthy: a normal run right after it must succeed
quickly. Run only against your own local stack.
"""

from __future__ import annotations

import re
import time
from collections.abc import Iterator

import docker
import pytest

from tests.conftest import SafeRunClient, assert_no_leaked_sandboxes

# Prints the sandbox's container id. Docker bind-mounts /etc/hostname from
# <docker root>/containers/<id>/hostname, and mountinfo shows that source path.
# The sandbox's own container id, seen from inside: runc shows it in the bind
# mount of /etc/hostname (mountinfo); gVisor shows it in /proc/self/cgroup.
PRINT_CONTAINER_ID = (
    "import re as _re\n"
    "_m = _re.search(r'containers/([0-9a-f]{64})/hostname', open('/proc/self/mountinfo').read())"
    " or _re.search(r':/([0-9a-f]{64})$', open('/proc/self/cgroup').read(), _re.M)\n"
    "print('CID=' + (_m.group(1) if _m else 'unknown'))\n"
)
CID_RE = re.compile(r"CID=([0-9a-f]{64}|unknown)")


def container_id_from(stdout: str) -> str | None:
    m = CID_RE.search(stdout)
    return None if m is None or m.group(1) == "unknown" else m.group(1)


@pytest.fixture(scope="session")
def docker_client() -> docker.DockerClient:
    try:
        client = docker.from_env(version="auto")
        client.ping()
    except docker.errors.DockerException as exc:
        pytest.fail(f"Docker is not reachable: {exc}")
    return client


def wait_container_gone(client: docker.DockerClient, cid: str, timeout: float = 20) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            client.containers.get(cid)
        except docker.errors.NotFound:
            return True
        time.sleep(0.25)
    return False


@pytest.fixture(scope="session", autouse=True)
def no_leaked_sandboxes(docker_client: docker.DockerClient) -> Iterator[None]:
    yield
    assert_no_leaked_sandboxes(docker_client)


@pytest.fixture
def healthy_after(api: SafeRunClient) -> Iterator[None]:
    """After the attack: a normal run must still succeed, and quickly."""
    yield
    t0 = time.monotonic()
    run = api.run("print('still healthy')", timeout_s=10)
    assert run["status"] == "succeeded", run
    assert run["stdout"] == "still healthy\n"
    assert time.monotonic() - t0 < 30, "service is slow after the attack"
