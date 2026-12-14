"""The MCP server's tool surface, through a real MCP client connected in memory.

The SafeRun API is faked with httpx.MockTransport;
tests/integration/test_agent_and_mcp.py uses the real stack, in memory and over stdio.
"""

from __future__ import annotations

import json
from typing import Any

import httpx
from mcp import Client

from mcp_server.server import build_server, format_run
from saferun.client import SafeRunClient

RUN = {
    "run_id": "r-1",
    "status": "succeeded",
    "exit_code": 0,
    "stdout": "hello\n",
    "stderr": "",
    "output_truncated": False,
    "output_files": [{"path": "chart.png", "size_bytes": 10, "sha256": "x"}],
    "error_reason": None,
}


def fake_api(seen: list[tuple[str, str, Any]]) -> Any:
    def handler(req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content) if req.content else None
        seen.append((req.method, req.url.path, body))
        path = req.url.path
        if path == "/v1/runs":
            return httpx.Response(200, json=RUN)
        if path == "/v1/sessions":
            return httpx.Response(
                201, json={"session_id": "s-1", "status": "active", "expires_at": "t"}
            )
        if path == "/v1/sessions/s-1":
            return httpx.Response(200, json={"session_id": "s-1", "status": "closed"})
        if path.endswith("/files/chart.png"):
            return httpx.Response(200, content=b"\x89PNG\r\n\x1a\nfake")
        if path.endswith("/files/notes.txt"):
            return httpx.Response(200, content="résumé ✓".encode())
        if path.endswith("/files/blob.bin"):
            return httpx.Response(200, content=b"\xff\xfe\x00")
        return httpx.Response(
            404, json={"error": {"code": "not_found", "message": "nope", "details": {}}}
        )

    return lambda: SafeRunClient("http://api", "sk", transport=httpx.MockTransport(handler))


def text_of(result: Any) -> str:
    return "\n".join(c.text for c in result.content if getattr(c, "type", "") == "text")


async def test_tools_and_descriptions() -> None:
    async with Client(build_server(fake_api([]))) as c:
        tools = {t.name: t for t in (await c.list_tools()).tools}
    assert set(tools) == {
        "run_python",
        "create_session",
        "run_in_session",
        "close_session",
        "get_output_file",
    }
    # Models must learn where to put files, from the descriptions alone.
    assert "/workspace/out/" in (tools["run_python"].description or "")
    assert (
        "/workspace/out/" in tools["run_python"].input_schema["properties"]["code"]["description"]
    )
    assert tools["run_python"].input_schema["required"] == ["code"]


async def test_run_python_passes_files_and_formats_result() -> None:
    seen: list[tuple[str, str, Any]] = []
    async with Client(build_server(fake_api(seen))) as c:
        res = await c.call_tool("run_python", {"code": "print('hello')", "files": {"a.txt": "hi"}})
    assert not res.is_error
    out = text_of(res)
    assert "status: succeeded" in out and "hello" in out and "chart.png (10 bytes)" in out
    method, path, body = seen[0]
    assert (method, path) == ("POST", "/v1/runs")
    assert body["files"][0]["path"] == "a.txt" and "session_id" not in body


async def test_session_tools() -> None:
    seen: list[tuple[str, str, Any]] = []
    async with Client(build_server(fake_api(seen))) as c:
        created = text_of(await c.call_tool("create_session", {}))
        ran = await c.call_tool("run_in_session", {"session_id": "s-1", "code": "x = 1"})
        closed = text_of(await c.call_tool("close_session", {"session_id": "s-1"}))
    assert "session_id: s-1" in created and "is closed" in closed
    assert seen[1][2]["session_id"] == "s-1" and not ran.is_error
    assert seen[2][:2] == ("DELETE", "/v1/sessions/s-1")


async def test_get_output_file_image_text_binary_and_missing() -> None:
    async with Client(build_server(fake_api([]))) as c:
        img = await c.call_tool("get_output_file", {"run_id": "r-1", "path": "chart.png"})
        txt = await c.call_tool("get_output_file", {"run_id": "r-1", "path": "notes.txt"})
        binary = await c.call_tool("get_output_file", {"run_id": "r-1", "path": "blob.bin"})
        missing = await c.call_tool("get_output_file", {"run_id": "r-1", "path": "nope.txt"})
    assert img.content[0].type == "image" and img.content[0].mime_type == "image/png"
    assert text_of(txt) == "résumé ✓"
    assert "binary file of 3 bytes" in text_of(binary)
    assert missing.is_error and "404 not_found" in text_of(missing)


async def test_invalid_arguments_are_rejected_before_calling_the_api() -> None:
    seen: list[tuple[str, str, Any]] = []
    async with Client(build_server(fake_api(seen))) as c:
        res = await c.call_tool("run_python", {"code": "1", "timeout_s": 999})
    assert res.is_error and seen == []


def test_format_run_clips_long_output() -> None:
    out = format_run({**RUN, "stdout": "x" * 20_000, "output_files": []})
    assert "more characters cut" in out and "save files to /workspace/out/" in out
