"""run_code's handling of a sandbox that stops on its own (gVisor OOM, crash)."""

from __future__ import annotations

from typing import Any

from saferun.sandbox.runner import DIED_WAIT_S, EXEC_LOST, run_code
from saferun.sandbox.runtime import CollectedFiles, ExecResult, SandboxExit, SandboxHandle

H: Any = SandboxHandle(id="c" * 64, spec=None, created_at=0.0)  # type: ignore[arg-type]


class FakeRuntime:
    name = "runsc"

    def __init__(self, result: ExecResult, died: SandboxExit | None, oom_count: int = 0) -> None:
        self.result = result
        self.died = died
        self.oom_count = oom_count
        self.exit_state_waits: list[float] = []
        self.collected = False

    async def put_files(self, h: Any, files: dict[str, bytes]) -> None:
        return None

    async def exec(self, h: Any, argv: list[str], **_: Any) -> ExecResult:
        return self.result

    async def exit_state(self, h: Any, wait_s: float = 0.0) -> SandboxExit | None:
        self.exit_state_waits.append(wait_s)
        return self.died

    async def oom_kill_count(self, h: Any) -> int | None:
        return self.oom_count

    async def get_files(self, h: Any, *_: Any) -> CollectedFiles:
        self.collected = True
        return CollectedFiles()


def ended(code: int | None, ms: int = 200) -> ExecResult:
    return ExecResult(exit_code=code, stdout=b"", stderr=b"", truncated=False, duration_ms=ms)


async def go(rt: FakeRuntime) -> Any:
    return await run_code(rt, H, code="pass", files={}, timeout_s=10)  # type: ignore[arg-type]


async def test_whole_sandbox_killed_by_oom_is_reported_as_oom() -> None:
    # gVisor: the memory limit covers the Sentry; the host OOM killer stops it all.
    rt = FakeRuntime(ended(EXEC_LOST), SandboxExit(oom_killed=True, exit_code=137))
    out = await go(rt)
    assert (out.status, out.error_reason) == ("killed", "oom_killed")
    assert out.sandbox_died and out.sandbox_gone and not out.sandbox_destroyed
    assert rt.exit_state_waits == [DIED_WAIT_S]  # a lost exec waits for Docker to notice
    assert not rt.collected  # nothing to collect from a stopped sandbox
    assert "the sandbox stopped during the run: out of memory" in out.stderr


async def test_crashed_sandbox_is_killed_not_a_platform_error() -> None:
    # gVisor under a fork bomb: the Sentry cannot get more threads and exits.
    rt = FakeRuntime(ended(EXEC_LOST), SandboxExit(oom_killed=False, exit_code=2))
    out = await go(rt)
    assert (out.status, out.error_reason) == ("killed", "sandbox_died")
    assert out.sandbox_gone and not rt.collected


async def test_runc_oom_kills_one_process_and_the_sandbox_lives_on() -> None:
    rt = FakeRuntime(ended(137), died=None, oom_count=1)
    out = await go(rt)
    assert (out.status, out.error_reason) == ("killed", "oom_killed")
    assert not out.sandbox_gone and rt.collected
    assert rt.exit_state_waits == [0.0]  # a normal exit code: no waiting


async def test_plain_failure_and_success() -> None:
    failed = FakeRuntime(ended(1), died=None)
    out = await go(failed)
    assert (out.status, out.error_reason) == ("failed", None) and failed.collected

    ok = FakeRuntime(ended(0), died=None)
    out = await go(ok)
    assert out.status == "succeeded" and ok.exit_state_waits == []
