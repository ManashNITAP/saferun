"""The sandbox runtime interface (SPEC 8.6, ADR 0004).

Everything above this layer (worker, pool, sessions, tests, benchmarks) talks to a
``SandboxRuntime``. The Docker driver implements it for both ``runc`` and
``runsc`` (gVisor); a Firecracker driver could implement it too. That is what makes
"compare isolation levels" a configuration change rather than a rewrite.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Literal, Protocol

RuntimeName = Literal["runc", "runsc"]
NetworkMode = Literal["none", "allowlist"]
StreamName = Literal["stdout", "stderr"]
# Called for every output chunk while code runs (used for live streaming).
ChunkCallback = Callable[[StreamName, bytes], Awaitable[None]]
# Why an exec was stopped by us (None = the process ended on its own).
KillReason = Literal["output_limit", "watchdog", "cancelled"]


@dataclass(frozen=True)
class SandboxSpec:
    """What sandbox to create. Limits are fixed for the sandbox's whole life."""

    runtime: RuntimeName
    image: str
    memory_mb: int
    cpus: float
    pids: int
    network: NetworkMode = "none"
    # Allowlist mode only: the per-run internal Docker network to attach to.
    network_name: str | None = None
    env: dict[str, str] = field(default_factory=dict)
    labels: dict[str, str] = field(default_factory=dict)


@dataclass
class SandboxHandle:
    """A live sandbox (one container)."""

    id: str
    spec: SandboxSpec
    created_at: float
    network_name: str | None = None


@dataclass
class ExecResult:
    """Outcome of one command run inside a sandbox."""

    exit_code: int | None
    stdout: bytes
    stderr: bytes
    truncated: bool
    duration_ms: int
    killed_reason: KillReason | None = None
    # True when we destroyed the sandbox to stop the command.
    sandbox_destroyed: bool = False

    @property
    def timed_out(self) -> bool:
        """The outer watchdog fired (the inner ``timeout`` did not end the command)."""
        return self.killed_reason == "watchdog"


@dataclass
class SandboxExit:
    """How a sandbox stopped *by itself* (not by us)."""

    oom_killed: bool  # Docker saw the memory limit's OOM killer end it
    exit_code: int | None  # None if the container is already gone


@dataclass
class CollectedFiles:
    """Files copied out of ``/workspace/out`` after a run."""

    files: dict[str, bytes] = field(default_factory=dict)
    # Human-readable reasons for entries we refused (symlinks, traversal, ...).
    rejected: list[str] = field(default_factory=list)
    # True when the run produced more than the output-files cap.
    over_limit: bool = False


class SandboxError(RuntimeError):
    """A platform problem (our fault, not the user's): Docker failed, etc."""

    def __init__(self, reason: str, message: str) -> None:
        super().__init__(message)
        self.reason = reason


class SandboxRuntime(Protocol):
    """Operations every isolation backend must provide."""

    name: RuntimeName

    async def create(self, spec: SandboxSpec) -> SandboxHandle: ...

    async def put_files(self, h: SandboxHandle, files: dict[str, bytes]) -> None: ...

    async def exec(
        self,
        h: SandboxHandle,
        argv: list[str],
        timeout_s: float,
        max_output_bytes: int,
        on_chunk: ChunkCallback | None = None,
        cancel: asyncio.Event | None = None,
    ) -> ExecResult: ...

    async def get_files(
        self, h: SandboxHandle, directory: str, max_total_bytes: int, max_files: int
    ) -> CollectedFiles: ...

    async def destroy(self, h: SandboxHandle) -> None: ...

    async def is_running(self, h: SandboxHandle) -> bool: ...

    async def oom_kill_count(self, h: SandboxHandle) -> int | None: ...

    async def exit_state(self, h: SandboxHandle, wait_s: float = 0.0) -> SandboxExit | None:
        """None while the sandbox runs (waiting up to ``wait_s`` for it to stop)."""
        ...
