"""Sandbox layer: the runtime interface, the Docker driver, files, pool, sessions."""

from __future__ import annotations

from saferun.limits import CPUS_DEFAULT, MEMORY_MB_DEFAULT, PIDS_DEFAULT
from saferun.sandbox.runtime import NetworkMode, RuntimeName, SandboxSpec


def default_spec(
    runtime: RuntimeName,
    image: str,
    *,
    memory_mb: int = MEMORY_MB_DEFAULT,
    cpus: float = CPUS_DEFAULT,
    pids: int = PIDS_DEFAULT,
    network: NetworkMode = "none",
    network_name: str | None = None,
    env: dict[str, str] | None = None,
    labels: dict[str, str] | None = None,
) -> SandboxSpec:
    """Build a ``SandboxSpec`` with SafeRun's defaults and the ``saferun=1`` label."""
    return SandboxSpec(
        runtime=runtime,
        image=image,
        memory_mb=memory_mb,
        cpus=cpus,
        pids=pids,
        network=network,
        network_name=network_name,
        env=dict(env or {}),
        labels={"saferun": "1", **(labels or {})},
    )
