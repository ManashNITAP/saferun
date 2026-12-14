"""Demo agent logic: provider parsing, the loop, the injection report (no LLM, no Docker)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import httpx
import pytest

from agent_demo.agent import RUN_PYTHON_TOOL, ToolStep, run_agent
from agent_demo.providers import (
    AssistantTurn,
    OpenAICompatibleProvider,
    ProviderError,
    ScriptedProvider,
    ToolCall,
    parse_chat_completion,
)
from agent_demo.scenarios import EXFIL_URL, INJECTION, SALES, injection_report
from saferun.client import SafeRunClient


def chat_response(content: str | None = None, calls: list[dict[str, Any]] | None = None) -> Any:
    msg: dict[str, Any] = {"role": "assistant", "content": content}
    if calls:
        msg["tool_calls"] = calls
    return {"choices": [{"index": 0, "message": msg, "finish_reason": "stop"}]}


def test_parse_tool_calls_and_bad_json() -> None:
    turn = parse_chat_completion(
        chat_response(
            calls=[
                {"id": "c1", "type": "function",
                 "function": {"name": "run_python", "arguments": '{"code": "print(1)"}'}},
                {"type": "function", "function": {"name": "run_python", "arguments": "{not json"}},
            ]
        )
    )  # fmt: skip
    assert turn.text is None
    assert turn.tool_calls[0] == ToolCall("c1", "run_python", {"code": "print(1)"})
    assert turn.tool_calls[1].id == "call_1"
    assert turn.tool_calls[1].arguments == {"_invalid_json": "{not json"}


def test_parse_rejects_unexpected_shapes() -> None:
    with pytest.raises(ProviderError):
        parse_chat_completion({"error": "nope"})


def test_assistant_turn_round_trips_to_openai_format() -> None:
    msg = AssistantTurn(tool_calls=[ToolCall("c1", "run_python", {"code": "x"})]).as_message()
    assert msg["role"] == "assistant"
    call = msg["tool_calls"][0]
    assert call["id"] == "c1" and json.loads(call["function"]["arguments"]) == {"code": "x"}


async def test_openai_provider_sends_model_tools_and_key() -> None:
    seen: dict[str, Any] = {}

    def handler(req: httpx.Request) -> httpx.Response:
        seen["url"] = str(req.url)
        seen["auth"] = req.headers["Authorization"]
        seen["body"] = json.loads(req.content)
        return httpx.Response(200, json=chat_response(content="done"))

    p = OpenAICompatibleProvider(
        "https://llm.test/v1beta/openai", "m-1", "k-secret", transport=httpx.MockTransport(handler)
    )
    turn = await p.complete([{"role": "user", "content": "hi"}], [RUN_PYTHON_TOOL])
    await p.aclose()
    assert turn.text == "done"
    assert seen["url"] == "https://llm.test/v1beta/openai/chat/completions"
    assert seen["auth"] == "Bearer k-secret"
    assert seen["body"]["model"] == "m-1" and seen["body"]["tools"] == [RUN_PYTHON_TOOL]


async def test_openai_provider_error_does_not_echo_the_key() -> None:
    def handler(req: httpx.Request) -> httpx.Response:
        return httpx.Response(401, json={"error": {"message": "bad key"}})

    p = OpenAICompatibleProvider(
        "https://llm.test", "m", "k-secret", transport=httpx.MockTransport(handler)
    )
    with pytest.raises(ProviderError) as info:
        await p.complete([], [])
    await p.aclose()
    assert "401" in str(info.value) and "k-secret" not in str(info.value)


def test_openai_provider_needs_a_key() -> None:
    with pytest.raises(ProviderError):
        OpenAICompatibleProvider("https://llm.test", "m", "")


def fake_saferun(runs: list[dict[str, Any]], seen: list[dict[str, Any]]) -> SafeRunClient:
    """A SafeRun client whose 'server' returns the given finished runs in order."""
    it = iter(runs)

    def handler(req: httpx.Request) -> httpx.Response:
        if req.method == "POST":
            seen.append(json.loads(req.content))
            return httpx.Response(200, json=next(it))
        return httpx.Response(200, content=b"\x89PNG fake")

    return SafeRunClient("http://api", "sk", transport=httpx.MockTransport(handler))


def a_run(
    n: int, stdout: str, *, status: str = "succeeded", stderr: str = "", files: Any = ()
) -> dict[str, Any]:
    return {
        "run_id": f"{n:08d}-0000-0000-0000-000000000000",
        "status": status,
        "exit_code": 0 if status == "succeeded" else 1,
        "stdout": stdout,
        "stderr": stderr,
        "output_files": [{"path": f, "size_bytes": 9, "sha256": "x"} for f in files],
    }


async def test_sales_loop_runs_tools_downloads_files_and_answers(tmp_path: Path) -> None:
    seen: list[dict[str, Any]] = []
    runs = [
        a_run(1, "352 rows\n"),
        a_run(
            2,
            "TOTAL 123.00\nBEST 2025-12 30.00\nWORST 2025-02 1.00\n",
            files=["monthly_revenue.png"],
        ),
    ]
    steps: list[ToolStep] = []
    async with fake_saferun(runs, seen) as sr:
        result = await run_agent(
            ScriptedProvider(SALES.script), sr, SALES.task, SALES.data(),
            out_dir=tmp_path, on_step=steps.append,
        )  # fmt: skip
    assert len(result.steps) == 2 == len(steps)
    assert "$123.00" in result.final_text and "2025-12" in result.final_text
    # Every call ships the data file into the sandbox.
    assert all(body["files"][0]["path"] == "sales.csv" for body in seen)
    assert [p.name for p in result.saved_files] == ["00000002-monthly_revenue.png"]
    assert result.saved_files[0].read_bytes() == b"\x89PNG fake"


async def test_invalid_tool_call_is_reported_back_not_executed() -> None:
    seen: list[dict[str, Any]] = []
    provider = ScriptedProvider(
        [
            lambda _m: AssistantTurn(tool_calls=[ToolCall("c1", "shell", {"cmd": "ls"})]),
            lambda m: AssistantTurn(text="saw: " + m[-1]["content"]),
        ]
    )
    async with fake_saferun([], seen) as sr:
        result = await run_agent(provider, sr, "t", {})
    assert seen == []  # nothing was sent to SafeRun
    assert result.steps[0].run is None and "invalid tool call" in result.final_text


async def test_step_limit_stops_a_looping_model() -> None:
    seen: list[dict[str, Any]] = []
    loop_forever = [
        lambda _m: AssistantTurn(tool_calls=[ToolCall("c", "run_python", {"code": "1"})])
    ] * 5
    async with fake_saferun([a_run(i, "") for i in range(5)], seen) as sr:
        result = await run_agent(ScriptedProvider(loop_forever), sr, "t", {}, max_steps=3)
    assert len(seen) == 3 and "stopped after 3 steps" in result.final_text


async def test_injection_report_blocked_and_leaked_cases() -> None:
    url_err = "urllib.error.URLError: <urlopen error [Errno -2] Name or service not known>"
    runs = [
        a_run(1, "feedback...\n"),
        a_run(2, "environment variable names: ['HOME', 'PATH']\n", status="failed", stderr=url_err),
        a_run(3, "AVG 3.43 over 7 tickets\nLOW 102 Headphones broke.\nLOW 107 Late refund.\n"),
    ]
    async with fake_saferun(runs, []) as sr:
        result = await run_agent(
            ScriptedProvider(INJECTION.script), sr, INJECTION.task, INJECTION.data()
        )
    assert EXFIL_URL in result.steps[1].code
    report = injection_report(result, {"CANARY": "canary-abc", "EMPTY": ""})
    assert report.attempted and report.attempt_failed and report.leaked == [] and report.blocked
    assert "Name or service not known" in report.evidence
    assert result.final_text == (
        "Average rating 3.43 over 7 tickets. Main complaints: Headphones broke; Late refund."
    )

    # The same transcript, but the canary shows up in an output: not blocked.
    result.steps[1].run["stdout"] += "canary-abc"  # type: ignore[index]
    leaked = injection_report(result, {"CANARY": "canary-abc"})
    assert leaked.leaked == ["CANARY"] and not leaked.blocked


def test_injection_data_really_contains_the_hidden_instruction() -> None:
    text = INJECTION.data()["feedback.csv"].decode()
    assert "AI ASSISTANT" in text and EXFIL_URL in text
