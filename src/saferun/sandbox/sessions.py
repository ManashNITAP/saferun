"""Session sandboxes (SPEC 8.10): one long-lived container per session.

A session keeps ``/workspace`` between runs, like a notebook kernel. The database
row is the source of truth (status, container id, limits); any worker may exec
into the container because all workers share one Docker host.

What survives between runs of a session: files in ``/workspace`` (including
``out/``) and ``/tmp``, and also any background process a run started that is
still alive (a run ends when its main process exits). That is by design and
stays inside one tenant's session: such processes share the session's CPU,
memory and pids limits, and die when the session is closed or expires. One-shot
runs never have this: their sandbox is destroyed after every run (attack 22).
"""

from __future__ import annotations

import time

from saferun.sandbox import default_spec
from saferun.sandbox.runtime import RuntimeName, SandboxHandle, SandboxSpec


def session_spec(
    runtime: RuntimeName,
    image: str,
    *,
    session_id: str,
    worker_id: str,
    memory_mb: int,
    cpus: float,
    pids: int,
) -> SandboxSpec:
    """Same hardening as every sandbox; network is always ``none`` for sessions."""
    return default_spec(
        runtime,
        image,
        memory_mb=memory_mb,
        cpus=cpus,
        pids=pids,
        labels={
            "saferun.kind": "session",
            "saferun.session_id": session_id,
            "saferun.worker": worker_id,  # creator only; not the owner (any worker may use it)
            "saferun.created_at": str(int(time.time())),
        },
    )


def session_handle(container_id: str, spec: SandboxSpec, created_at: float) -> SandboxHandle:
    """A handle for an existing session container (from its database row)."""
    return SandboxHandle(id=container_id, spec=spec, created_at=created_at)
