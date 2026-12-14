"""Behaviour of the Docker driver with real containers."""

from __future__ import annotations

import time

import pytest

from saferun.sandbox.docker_runtime import DockerRuntime
from saferun.sandbox.runner import run_code
from saferun.sandbox.runtime import SandboxHandle, StreamName

from .conftest import RunPy

pytestmark = pytest.mark.integration


async def test_hello_world(run_py: RunPy) -> None:
    res = await run_py("print('hello world')")
    assert res.status == "succeeded" and res.exit_code == 0
    assert res.stdout == "hello world\n"


async def test_pandas_on_input_csv(run_py: RunPy) -> None:
    csv = b"month,revenue\n1,100\n2,150\n3,120\n"
    code = "import pandas as pd\nprint(int(pd.read_csv('data.csv').revenue.sum()))"
    res = await run_py(code, files={"data.csv": csv})
    assert res.status == "succeeded", res.stderr
    assert res.stdout.strip() == "370"


async def test_chart_saved_to_out(run_py: RunPy) -> None:
    code = (
        "import matplotlib.pyplot as plt\n"
        "plt.plot([1, 2, 3], [3, 1, 2]); plt.savefig('out/chart.png')\n"
        "open('out/notes.txt', 'w').write('done')\n"
    )
    res = await run_py(code, timeout_s=30)
    assert res.status == "succeeded", res.stderr
    assert res.files["chart.png"].startswith(b"\x89PNG")
    assert res.files["notes.txt"] == b"done"


async def test_nonzero_exit_is_failed(run_py: RunPy) -> None:
    res = await run_py("import sys\nprint('bad input', file=sys.stderr)\nsys.exit(3)")
    assert (res.status, res.exit_code) == ("failed", 3)
    assert "bad input" in res.stderr


async def test_output_streams_live(runtime: DockerRuntime, sandbox: SandboxHandle) -> None:
    seen: list[tuple[float, StreamName, bytes]] = []

    async def on_chunk(stream: StreamName, data: bytes) -> None:
        seen.append((time.monotonic(), stream, data))

    code = "import time, sys\nprint('first')\ntime.sleep(1.5)\nprint('second', file=sys.stderr)"
    res = await run_code(runtime, sandbox, code=code, files={}, timeout_s=10, on_chunk=on_chunk)
    assert res.status == "succeeded"
    first = next(t for t, s, d in seen if b"first" in d)
    second = next(t for t, s, d in seen if b"second" in d and s == "stderr")
    # 'first' arrived while the program was still sleeping, not at the end.
    assert second - first > 1.0


async def test_invalid_utf8_and_nul_are_safe(run_py: RunPy) -> None:
    res = await run_py("import sys\nsys.stdout.buffer.write(b'a\\xff\\x00b')")
    assert res.status == "succeeded"
    assert res.stdout == "a��b"


async def test_hardening_settings_applied(runtime: DockerRuntime, sandbox: SandboxHandle) -> None:
    attrs = runtime.client.api.inspect_container(sandbox.id)
    hc, cfg = attrs["HostConfig"], attrs["Config"]
    assert hc["ReadonlyRootfs"] is True
    assert hc["Privileged"] is False
    assert hc["CapDrop"] == ["ALL"] and not hc.get("CapAdd")
    assert "no-new-privileges" in hc["SecurityOpt"]
    assert not any("unconfined" in o for o in hc["SecurityOpt"])
    assert hc["NetworkMode"] == "none"
    assert hc["IpcMode"] == "private"
    assert hc["PidMode"] in ("", "private")
    assert hc["PidsLimit"] == 64
    assert hc["Memory"] == hc["MemorySwap"] == 256 * 1024 * 1024
    assert hc["NanoCpus"] == 500_000_000
    assert hc["Init"] is True
    assert set(hc["Tmpfs"]) == {"/workspace", "/tmp"}
    assert "noexec" in hc["Tmpfs"]["/tmp"]
    assert not hc.get("Binds") and not attrs.get("Mounts")
    assert cfg["User"] == "65534:65534"
    assert cfg["Hostname"] == "sandbox"
    ulimits = {u["Name"]: u["Soft"] for u in hc["Ulimits"]}
    assert ulimits == {"nofile": 256, "fsize": 50 * 1024 * 1024, "core": 0}
    env_names = {e.split("=", 1)[0] for e in cfg["Env"]}
    assert not {n for n in env_names if n.startswith("SAFERUN") or "PASSWORD" in n}
