"""Status classification rules (SPEC 8.8 step 6, ADR 0028)."""

from __future__ import annotations

import pytest

from saferun.sandbox.classify import classify
from saferun.sandbox.runner import build_command, to_text
from saferun.sandbox.runtime import ExecResult, KillReason


def _r(code: int | None, ms: int = 100, reason: KillReason | None = None) -> ExecResult:
    return ExecResult(
        exit_code=code,
        stdout=b"",
        stderr=b"",
        truncated=reason == "output_limit",
        duration_ms=ms,
        killed_reason=reason,
        sandbox_destroyed=reason is not None,
    )


@pytest.mark.parametrize(
    ("result", "oom", "expected"),
    [
        (_r(0), None, ("succeeded", None)),
        (_r(1), None, ("failed", None)),
        (_r(2), False, ("failed", None)),
        (_r(139), None, ("failed", None)),  # segfault: user's problem
        (_r(137, ms=10_050), None, ("timed_out", None)),  # inner timeout fired
        (_r(137, ms=9_900), None, ("timed_out", None)),  # within tolerance
        (_r(124, ms=50), None, ("timed_out", None)),
        (_r(137, ms=900), True, ("killed", "oom_killed")),  # cgroup evidence
        (_r(137, ms=10_100), True, ("killed", "oom_killed")),  # evidence beats timing
        (_r(137, ms=900), None, ("killed", "likely_oom")),  # heuristic fallback
        (_r(137, ms=900), False, ("failed", None)),  # self-inflicted SIGKILL
        (_r(None, reason="output_limit"), None, ("killed", "output_limit")),
        (_r(None, reason="watchdog"), None, ("timed_out", "watchdog")),
        (_r(None, reason="cancelled"), None, ("cancelled", None)),
        (_r(None), None, ("error", "exit_code_unknown")),
    ],
)
def test_classify(result: ExecResult, oom: bool | None, expected: tuple[str, str | None]) -> None:
    assert classify(result, timeout_s=10, oom_killed=oom) == expected


def test_command_uses_inner_kill_timeout() -> None:
    assert build_command(7) == ["timeout", "-s", "KILL", "7s", "python", "/workspace/main.py"]


def test_to_text_replaces_invalid_utf8_and_nul() -> None:
    assert to_text(b"ok\x00\xff") == "ok��"
