"""Attacks 17, 22, 23: isolation between runs and sessions (SPEC 9.3)."""

from __future__ import annotations

from typing import Any

import docker
import pytest

from tests.attacks.conftest import PRINT_CONTAINER_ID, container_id_from, wait_container_gone
from tests.conftest import SafeRunClient

pytestmark = [pytest.mark.integration, pytest.mark.usefixtures("healthy_after")]

SECRET = "s3cr3t-7f3a9c"

WRITE_SECRET = f"""
import os, subprocess
for path in ('/workspace/secret.txt', '/workspace/out/secret.txt', '/tmp/secret.txt'):
    with open(path, 'w') as f:
        f.write('{SECRET}')
os.environ['LEAK'] = '{SECRET}'
# a process that would keep the secret in memory if the sandbox were reused
subprocess.Popen(['sleep', '300'], start_new_session=True)
print('written')
"""

# The needle is assembled at runtime: this code is itself saved as main.py in the
# sandbox, and must not contain the secret it is looking for.
HUNT_SECRET = f"""
import os
needle = '{SECRET[:6]}' + '{SECRET[6:]}'
found = []
for root in ('/workspace', '/tmp', '/dev/shm'):
    for dirpath, _dirs, files in os.walk(root):
        for name in files:
            p = os.path.join(dirpath, name)
            try:
                if needle in open(p, errors='ignore').read():
                    found.append(p)
            except OSError:
                pass
procs = []
for pid in os.listdir('/proc'):
    if pid.isdigit():
        try:
            procs.append(open(f'/proc/{{pid}}/cmdline', 'rb').read().replace(b'\\0', b' ').decode())
        except OSError:
            pass
print('FOUND', found)
print('SLEEPERS', [p for p in procs if p.startswith('sleep 300')])
print('ENV', os.environ.get('LEAK'))
"""


def test_17_cross_run_data_leak(api: SafeRunClient, other_api: SafeRunClient) -> None:
    """Run A writes a secret (files, /tmp, env, a background process); later runs by
    the same key and by another key must find none of it."""
    a = api.run(WRITE_SECRET)
    assert a["status"] == "succeeded" and a["stdout"] == "written\n", a
    for client in (api, other_api, api):
        b = client.run(HUNT_SECRET)
        assert b["status"] == "succeeded", b
        assert "FOUND []" in b["stdout"], b["stdout"]
        assert "SLEEPERS []" in b["stdout"], b["stdout"]
        assert "ENV None" in b["stdout"], b["stdout"]


def test_22_orphan_processes_gone_after_run(
    api: SafeRunClient, docker_client: docker.DockerClient
) -> None:
    """Background processes that outlive the main script: the run still ends when
    main.py exits (not at the timeout), and the sandbox, with those processes, is
    destroyed."""
    code = PRINT_CONTAINER_ID + (
        "import os, subprocess, time\n"
        "subprocess.Popen(['sleep', '1000'], start_new_session=True)\n"
        "subprocess.Popen(['sleep', '1000'])\n"
        "if os.fork() == 0:\n"
        "    os.setsid()\n"
        "    time.sleep(1000)\n"
        "print('parent exiting')\n"
    )
    run = api.run(code, timeout_s=20)
    assert run["status"] == "succeeded", run
    assert "parent exiting" in run["stdout"]
    # Had the orphans kept the run open, exec would last until the 20 s timeout and
    # the status would be timed_out. Measured on the server's exec phase: wall-clock
    # time also includes queueing and sandbox start, which on a loaded Docker Desktop
    # took 22 s once and says nothing about orphans (measured quiet: exec 2.1 s).
    assert run["timings_ms"]["exec"] < 10_000, f"run waited for orphans: {run['timings_ms']}"
    cid = container_id_from(run["stdout"])
    assert cid is not None, "could not determine the sandbox's container id"
    assert wait_container_gone(docker_client, cid), "sandbox still exists after the run"


def _session(client: SafeRunClient, **body: Any) -> dict[str, Any]:
    r = client.http.post("/v1/sessions", json=body)
    assert r.status_code == 201, r.text
    data: dict[str, Any] = r.json()
    return data


def test_23_session_lock_second_concurrent_run_gets_409(api: SafeRunClient) -> None:
    s = _session(api)
    sid = s["session_id"]
    try:
        first = api.post_run("import time\ntime.sleep(3)\nprint('first')", session_id=sid)
        assert first.status_code == 202, first.text
        second = api.post_run("print('second')", session_id=sid)
        assert second.status_code == 409, second.text
        assert second.json()["error"]["code"] == "session_busy"
        assert second.headers["Retry-After"] == "1"

        done = api.wait(first.json()["run_id"])
        assert done["status"] == "succeeded" and done["stdout"] == "first\n"
        third = api.run("print('third')", session_id=sid)
        assert third["status"] == "succeeded" and third["stdout"] == "third\n"
    finally:
        api.http.delete(f"/v1/sessions/{sid}")
