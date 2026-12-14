"""Spike for ADR 0012: does "stream a tar into `tar -x` over exec stdin" work?

The sandbox root is read-only and /workspace is a tmpfs, where Docker's own
archive API is unreliable. This proves our approach works on each runtime, and
that the chunked base64 fallback works too.
"""

from __future__ import annotations

import hashlib
import os
import time

import docker
import pytest

from saferun.sandbox import default_spec
from saferun.sandbox.docker_runtime import DockerRuntime, UploadMode

from .conftest import IMAGE, TEST_LABELS, runtime_available

pytestmark = pytest.mark.integration

RUNTIMES = ["runc", pytest.param("runsc", marks=pytest.mark.runsc)]


@pytest.mark.parametrize("runtime_name", RUNTIMES)
@pytest.mark.parametrize("upload_mode", ["stdin", "base64"])
async def test_files_arrive_in_tmpfs(
    docker_client: docker.DockerClient, runtime_name: str, upload_mode: UploadMode
) -> None:
    if not runtime_available(docker_client, runtime_name):
        pytest.skip(f"{runtime_name} is not registered in this Docker engine (docs/SETUP.md)")
    rt = DockerRuntime(runtime_name, client=docker_client, upload_mode=upload_mode)  # type: ignore[arg-type]
    if upload_mode == "stdin" and str(rt.client.api.base_url).endswith("localnpipe"):
        pytest.skip("Windows named pipes cannot half-close (ADR 0027); run in the tests container")

    big = os.urandom(3 * 1024 * 1024)
    files = {"a.txt": b"hello\n", "nested/dir/big.bin": big}
    h = await rt.create(default_spec(rt.name, IMAGE, labels=TEST_LABELS))
    try:
        t0 = time.monotonic()
        await rt.put_files(h, files)
        upload_ms = (time.monotonic() - t0) * 1000
        code, out, err = await rt.run_simple(
            h,
            [
                "sh",
                "-c",
                "sha256sum a.txt nested/dir/big.bin; stat -c '%u %n' a.txt out; "
                "grep ' /workspace ' /proc/mounts",
            ],
        )
    finally:
        await rt.destroy(h)

    text = out.decode()
    assert code == 0, err
    assert hashlib.sha256(b"hello\n").hexdigest() in text
    assert hashlib.sha256(big).hexdigest() in text
    assert "65534 a.txt" in text and "65534 out" in text  # owned by the sandbox user
    assert "tmpfs" in text  # landed in the in-memory filesystem
    print(f"\n[spike] {runtime_name}/{upload_mode}: 3 MB upload took {upload_ms:.0f} ms")


async def test_upload_failure_is_reported(runtime: DockerRuntime) -> None:
    """If tar cannot extract (no space), put_files raises a SandboxError."""
    from saferun.sandbox.runtime import SandboxError

    h = await runtime.create(default_spec(runtime.name, IMAGE, labels=TEST_LABELS))
    try:
        # 9 x 15 MB = 135 MB > the 128 MB /workspace tmpfs.
        files = {f"f{i}.bin": os.urandom(15 * 1024 * 1024) for i in range(9)}
        with pytest.raises(SandboxError) as exc:
            await runtime.put_files(h, files)
        assert exc.value.reason == "put_files_failed"
    finally:
        await runtime.destroy(h)
